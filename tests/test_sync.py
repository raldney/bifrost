"""Sync nativo do estado: snapshot, backends `dir:` e `s3://` (aws falso), escritor único."""

import gzip
import hashlib
import json
import os
import shutil
import sqlite3
import stat
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from bifrost import cli, core, sync
from bifrost.config import SyncCfg
from bifrost.core import ErroBifrost
from tests.conftest import fase, git
from tests.test_config import escrever

T0 = datetime(2026, 1, 1, 12, 0, 0, tzinfo=UTC)


def evento(con: sqlite3.Connection, n: int = 1, tamanho: int = 10) -> None:
    for _ in range(n):
        con.execute("INSERT INTO events (ts, kind, data) VALUES (1.0, 'x', ?)", ("y" * tamanho,))


@pytest.fixture
def banco(tmp_path: Path):
    c = core.abrir(tmp_path / "local" / "state.db")
    fase(c, "a")
    evento(c, 3)
    c.close()
    return tmp_path / "local" / "state.db"


@pytest.fixture
def dest(tmp_path: Path) -> sync.DestinoDir:
    return sync.DestinoDir(tmp_path / "remoto" / "repo")


def seq_de(caminho: Path) -> int:
    c = sqlite3.connect(caminho)
    try:
        return c.execute("SELECT coalesce(max(id),0) FROM events").fetchone()[0]
    finally:
        c.close()


def latest(dest: sync.DestinoDir) -> dict:
    return json.loads((dest.pasta / "LATEST.json").read_text())


def mudar_marcador(banco: Path, **campos) -> None:
    arq = banco.with_name("sync.json")
    dados = json.loads(arq.read_text())
    dados.update(campos)
    arq.write_text(json.dumps(dados))


# ── snapshot ────────────────────────────────────────────────────────────────────────────────


def test_snapshot_e_consistente_mesmo_com_escrita_durante_o_backup(tmp_path):
    caminho = tmp_path / "s.db"
    c = core.abrir(caminho)
    evento(c, 600, tamanho=1000)  # ~600 KB: o backup roda em várias etapas
    escritor = core.abrir(caminho)
    vezes = []

    def escrever_no_meio() -> None:
        if not vezes:
            evento(escritor, 50, tamanho=1000)
        vezes.append(1)

    arq, meta = sync.criar_snapshot(
        caminho, tmp_path / "tmp", agora=T0, durante_backup=escrever_no_meio
    )
    assert len(vezes) > 1  # houve mais de uma etapa: a escrita caiu no meio do backup
    copia = tmp_path / "copia.db"
    copia.write_bytes(gzip.decompress(arq.read_bytes()))
    con = sqlite3.connect(copia)
    assert con.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    n, maior = con.execute("SELECT count(*), max(id) FROM events").fetchone()
    assert n == maior == meta["seq"]  # o snapshot é um instante só: sem buracos


def test_snapshot_tem_nome_com_data_e_metadados(banco, tmp_path):
    arq, meta = sync.criar_snapshot(banco, tmp_path / "t", agora=T0)
    assert arq.name == "state-20260101T120000Z.db.gz"
    assert meta["arquivo"] == arq.name and meta["versao"] == 1
    assert meta["seq"] == 3 and meta["sha256"] == hashlib.sha256(arq.read_bytes()).hexdigest()
    assert meta["maquina"] and meta["escritor"]
    assert meta["quando"] == "2026-01-01T12:00:00Z"


def test_snapshot_de_banco_inexistente_e_erro_claro(tmp_path):
    with pytest.raises(ErroBifrost, match="no local state"):
        sync.criar_snapshot(tmp_path / "nao.db", tmp_path / "t", agora=T0)


# ── push no destino dir: ────────────────────────────────────────────────────────────────────


def test_push_grava_snapshot_e_latest_e_o_latest_por_ultimo(banco, dest):
    ordem: list[str] = []

    class Gravador(sync.DestinoDir):
        def enviar(self, origem: Path, nome: str) -> None:
            ordem.append(nome)
            super().enviar(origem, nome)

    d = Gravador(dest.pasta)
    r = sync.push(banco, d, reter=30, agora=T0)
    assert ordem == ["state-20260101T120000Z.db.gz", "LATEST.json"]
    assert latest(d)["arquivo"] == "state-20260101T120000Z.db.gz" and latest(d)["seq"] == 3
    assert r["seq"] == 3 and r["arquivo"] == "state-20260101T120000Z.db.gz"


def test_push_retem_so_os_n_mais_novos(banco, dest):
    for i in range(4):
        sync.push(banco, dest, reter=2, agora=T0 + timedelta(minutes=i), forcar=True)
    nomes = sorted(n for n in dest.listar() if n.startswith("state-"))
    assert nomes == ["state-20260101T120200Z.db.gz", "state-20260101T120300Z.db.gz"]


def test_push_com_reter_igual_ao_total_nao_apaga(banco, dest):
    for i in range(2):
        sync.push(banco, dest, reter=2, agora=T0 + timedelta(minutes=i), forcar=True)
    assert len([n for n in dest.listar() if n.startswith("state-")]) == 2


# ── trava do push: seq ──────────────────────────────────────────────────────────────────────


def _remoto_com_seq(
    banco: Path, dest: sync.DestinoDir, tmp_path: Path, seq: int, nome: str = "outro"
) -> None:
    outro = tmp_path / nome / "state.db"
    c = core.abrir(outro)
    evento(c, seq)
    c.close()
    sync.push(outro, dest, reter=5, agora=T0, forcar=True)


def test_push_recusa_quando_o_remoto_tem_seq_maior(banco, dest, tmp_path):
    _remoto_com_seq(banco, dest, tmp_path, 4)  # local = 3
    with pytest.raises(ErroBifrost, match="sync pull") as e:
        sync.push(banco, dest, reter=5, agora=T0 + timedelta(minutes=1))
    assert e.value.codigo == "SYNC_DIVERGED"


def test_push_aceita_seq_igual_e_seq_menor(banco, dest, tmp_path):
    _remoto_com_seq(banco, dest, tmp_path, 3)  # igual
    sync.push(banco, dest, reter=5, agora=T0 + timedelta(minutes=1))
    _remoto_com_seq(banco, dest, tmp_path, 2, "menor")  # menor
    sync.push(banco, dest, reter=5, agora=T0 + timedelta(minutes=2))
    assert latest(dest)["seq"] == 3


# ── trava do push: outra máquina depois do último sync ──────────────────────────────────────


def test_push_recusa_remoto_escrito_por_outra_maquina_apos_o_ultimo_sync(banco, dest):
    sync.push(banco, dest, reter=5, agora=T0)
    meta = latest(dest) | {"maquina": "outra-maquina", "sha256": "0" * 64}
    (dest.pasta / "LATEST.json").write_text(json.dumps(meta))
    with pytest.raises(ErroBifrost, match="another machine") as e:
        sync.push(banco, dest, reter=5, agora=T0 + timedelta(minutes=1))
    assert e.value.codigo == "SYNC_DIVERGED"


def test_push_aceita_remoto_de_outra_maquina_que_esta_no_marcador(banco, dest):
    sync.push(banco, dest, reter=5, agora=T0)
    meta = latest(dest) | {"maquina": "outra-maquina"}
    (dest.pasta / "LATEST.json").write_text(json.dumps(meta))
    sync.push(banco, dest, reter=5, agora=T0 + timedelta(minutes=1))  # sha igual ao do marcador


def test_push_recusa_remoto_de_outra_maquina_sem_marcador_nenhum(banco, dest, tmp_path):
    _remoto_com_seq(banco, dest, tmp_path, 3)
    meta = latest(dest) | {"maquina": "outra-maquina"}
    (dest.pasta / "LATEST.json").write_text(json.dumps(meta))
    with pytest.raises(ErroBifrost, match="another machine"):
        sync.push(banco, dest, reter=5, agora=T0 + timedelta(minutes=1))


def test_push_forcar_ignora_as_duas_travas(banco, dest, tmp_path):
    _remoto_com_seq(banco, dest, tmp_path, 9)
    sync.push(banco, dest, reter=5, agora=T0 + timedelta(minutes=1), forcar=True)
    assert latest(dest)["seq"] == 3


# ── pull ────────────────────────────────────────────────────────────────────────────────────


def _snapshot_de(tmp_path: Path, dest: sync.DestinoDir, seq: int, nome: str = "m") -> Path:
    origem = tmp_path / nome / "state.db"
    c = core.abrir(origem)
    fase(c, "remota")
    evento(c, seq)
    c.close()
    sync.push(origem, dest, reter=5, agora=T0, forcar=True)
    return origem


def test_pull_restaura_o_banco_e_guarda_o_antigo(banco, dest, tmp_path):
    _snapshot_de(tmp_path, dest, 5)
    r = sync.pull(banco, dest, agora=T0)
    assert seq_de(banco) == 5
    c = core.abrir(banco)
    assert c.execute("SELECT id FROM phases").fetchone()[0] == "remota"
    c.close()
    antes = banco.with_name("state.db.antes-pull-20260101T120000")
    assert antes.exists() and seq_de(antes) == 3
    assert r["seq"] == 5 and r["backup"] == str(antes)


def test_pull_recusa_quando_o_local_tem_seq_maior(banco, dest, tmp_path):
    _snapshot_de(tmp_path, dest, 2)  # local = 3
    with pytest.raises(ErroBifrost, match="has work") as e:
        sync.pull(banco, dest, agora=T0)
    assert e.value.codigo == "SYNC_DIVERGED"
    assert seq_de(banco) == 3


def test_pull_aceita_seq_igual_e_seq_menor_do_local(banco, dest, tmp_path):
    _snapshot_de(tmp_path, dest, 3)  # igual
    sync.pull(banco, dest, agora=T0)
    _snapshot_de(tmp_path, dest, 8, nome="m2")  # local (3) < 8
    sync.pull(banco, dest, agora=T0 + timedelta(seconds=1))
    assert seq_de(banco) == 8


def test_pull_forcar_substitui_mesmo_com_trabalho_local(banco, dest, tmp_path):
    _snapshot_de(tmp_path, dest, 1)
    sync.pull(banco, dest, agora=T0, forcar=True)
    assert seq_de(banco) == 1


def test_pull_em_maquina_nova_nao_precisa_de_backup(tmp_path, dest):
    _snapshot_de(tmp_path, dest, 4)
    novo = tmp_path / "nova" / "state.db"
    r = sync.pull(novo, dest, agora=T0)
    assert seq_de(novo) == 4 and r["backup"] is None
    assert not list(novo.parent.glob("*.antes-pull-*"))


def test_pull_com_checksum_corrompido_nao_substitui_nada(banco, dest, tmp_path):
    _snapshot_de(tmp_path, dest, 5)
    arq = dest.pasta / latest(dest)["arquivo"]
    arq.write_bytes(arq.read_bytes() + b"lixo")
    with pytest.raises(ErroBifrost, match="sha256") as e:
        sync.pull(banco, dest, agora=T0)
    assert e.value.codigo == "SYNC_CHECKSUM"
    assert seq_de(banco) == 3
    assert not list(banco.parent.glob("*.antes-pull-*"))
    assert sorted(p.name for p in banco.parent.iterdir() if p.name.startswith(".")) == []


def test_pull_remove_wal_e_shm_antigos_so_depois_de_trocar(dest, tmp_path):
    _snapshot_de(tmp_path, dest, 5)
    banco = tmp_path / "nova" / "state.db"  # sem banco: nada abre/limpa o WAL velho antes
    banco.parent.mkdir()
    wal, shm = banco.with_name("state.db-wal"), banco.with_name("state.db-shm")
    wal.write_bytes(b"velho")
    shm.write_bytes(b"velho")
    sync.pull(banco, dest, agora=T0)
    assert not wal.exists() and not shm.exists()
    assert seq_de(banco) == 5


def test_pull_sem_snapshot_remoto_diz_o_que_fazer(banco, dest):
    with pytest.raises(ErroBifrost, match="nothing to pull"):
        sync.pull(banco, dest, agora=T0)


def test_pull_recusa_nome_de_arquivo_fora_do_padrao(banco, dest, tmp_path):
    _snapshot_de(tmp_path, dest, 5)
    (dest.pasta / "LATEST.json").write_text(json.dumps(latest(dest) | {"arquivo": "../x.db.gz"}))
    with pytest.raises(ErroBifrost, match="unexpected"):
        sync.pull(banco, dest, agora=T0)


def test_push_e_pull_atualizam_o_marcador(banco, dest, tmp_path):
    sync.push(banco, dest, reter=5, agora=T0)
    m = json.loads(banco.with_name("sync.json").read_text())
    assert m["remoto"]["sha256"] == latest(dest)["sha256"] and m["seq"] == 3
    _snapshot_de(tmp_path, dest, 7)
    sync.pull(banco, dest, agora=T0 + timedelta(seconds=1))
    m = json.loads(banco.with_name("sync.json").read_text())
    assert m["remoto"]["sha256"] == latest(dest)["sha256"] and m["seq"] == 7


# ── chave estável do repositório ────────────────────────────────────────────────────────────


def test_chave_usa_nome_configurado_primeiro(repo):
    assert sync.chave_do_repo(repo, SyncCfg("dir:/x", nome="fixo")) == "fixo"


def test_chave_deriva_do_remote_origin(repo):
    git(repo, "remote", "set-url", "origin", "git@github.com:org/Meu_Repo.git")
    assert sync.chave_do_repo(repo, SyncCfg("dir:/x")) == "meu_repo"


def test_chave_sem_origin_cai_no_nome_da_pasta(tmp_path):
    pasta = tmp_path / "meu-projeto"
    pasta.mkdir()
    git(pasta, "init", "-q")
    assert sync.chave_do_repo(pasta, SyncCfg("dir:/x")) == "meu-projeto"


# ── backend s3:// com um `aws` falso ────────────────────────────────────────────────────────

AWS_FALSO = """#!{python}
import json, os, shutil, sys
raiz = os.environ["FAKE_S3_ROOT"]
with open(os.environ["FAKE_AWS_LOG"], "a") as f:
    f.write(json.dumps(sys.argv[1:]) + "\\n")
if os.environ.get("FAKE_AWS_FALHAR"):
    sys.stderr.write("An error occurred (ConnectTimeout): sem rede\\n")
    sys.exit(255)
args = [a for a in sys.argv[1:] if not a.startswith("--")]
def p(uri):
    return os.path.join(raiz, uri[len("s3://"):])
if args[:2] == ["s3", "cp"]:
    src, dst = args[2], args[3]
    if src.startswith("s3://"):
        if not os.path.exists(p(src)):
            sys.stderr.write("fatal error: An error occurred (404) when calling HeadObject\\n")
            sys.exit(1)
        shutil.copyfile(p(src), dst)
    else:
        os.makedirs(os.path.dirname(p(dst)), exist_ok=True)
        shutil.copyfile(src, p(dst))
elif args[:2] == ["s3", "ls"]:
    pasta = p(args[2])
    if not os.path.isdir(pasta):
        sys.exit(1)
    for n in sorted(os.listdir(pasta)):
        print(f"2026-01-01 12:00:00        10 {{n}}")
elif args[:2] == ["s3", "rm"]:
    os.remove(p(args[2]))
else:
    sys.exit(2)
"""


@pytest.fixture
def aws(tmp_path, monkeypatch):
    bin_ = tmp_path / "bin"
    bin_.mkdir()
    exe = bin_ / "aws"
    exe.write_text(AWS_FALSO.format(python=sys.executable))
    exe.chmod(exe.stat().st_mode | stat.S_IEXEC)
    monkeypatch.setenv("PATH", f"{bin_}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("FAKE_S3_ROOT", str(tmp_path / "s3"))
    log = tmp_path / "aws.log"
    monkeypatch.setenv("FAKE_AWS_LOG", str(log))

    def chamadas() -> list[list[str]]:
        return [json.loads(x) for x in log.read_text().splitlines()] if log.exists() else []

    return chamadas


def test_s3_push_e_pull_ida_e_volta_pelo_aws_falso(banco, aws, tmp_path):
    d = sync.DestinoS3("s3://bkt/pre fixo;rm -rf/repo")  # prefixo é dado, não shell
    sync.push(banco, d, reter=5, agora=T0)
    nova = tmp_path / "nova" / "state.db"
    sync.pull(nova, d, agora=T0)
    assert seq_de(nova) == 3
    chamadas = aws()
    assert all(c[0] == "s3" for c in chamadas)
    envios = [c[-1] for c in chamadas if c[1] == "cp" and not c[-2].startswith("s3://")]
    assert envios[-1] == "s3://bkt/pre fixo;rm -rf/repo/LATEST.json"  # LATEST por último
    assert envios[0].endswith(".db.gz")


def test_s3_retencao_apaga_os_mais_velhos_com_aws_rm(banco, aws, tmp_path):
    d = sync.DestinoS3("s3://bkt/repo")
    for i in range(3):
        sync.push(banco, d, reter=1, agora=T0 + timedelta(minutes=i), forcar=True)
    rms = [c for c in aws() if c[1] == "rm"]
    assert [c[-1] for c in rms] == [
        "s3://bkt/repo/state-20260101T120000Z.db.gz",
        "s3://bkt/repo/state-20260101T120100Z.db.gz",
    ]
    restantes = sorted(p.name for p in (tmp_path / "s3" / "bkt" / "repo").iterdir())
    assert restantes == ["LATEST.json", "state-20260101T120200Z.db.gz"]


def test_s3_sem_snapshot_no_prefixo_vazio_e_nada_a_baixar(banco, aws):
    assert sync.DestinoS3("s3://bkt/vazio").ler_latest() is None


def test_aws_ausente_vira_mensagem_clara(banco, monkeypatch, tmp_path):
    monkeypatch.setenv("PATH", str(tmp_path / "sem-nada"))
    with pytest.raises(ErroBifrost, match="aws") as e:
        sync.push(banco, sync.DestinoS3("s3://bkt/repo"), reter=5, agora=T0)
    assert e.value.codigo == "SYNC_FAILED"


def test_erro_de_rede_do_aws_vira_mensagem_com_o_texto_do_aws(banco, aws, monkeypatch):
    monkeypatch.setenv("FAKE_AWS_FALHAR", "1")
    with pytest.raises(ErroBifrost, match="ConnectTimeout") as e:
        sync.push(banco, sync.DestinoS3("s3://bkt/repo"), reter=5, agora=T0)
    assert e.value.codigo == "SYNC_FAILED"


# ── status ──────────────────────────────────────────────────────────────────────────────────


def test_status_sem_remoto(banco, dest):
    s = sync.status(banco, dest)
    assert s["divergencia"] == "sem_remoto" and s["local"]["seq"] == 3 and s["remoto"] is None


def test_status_iguais_depois_do_push(banco, dest):
    sync.push(banco, dest, reter=5, agora=T0)
    s = sync.status(banco, dest)
    assert s["divergencia"] == "iguais" and s["remoto"]["seq"] == 3


def test_status_remoto_mais_novo_local_mais_novo_e_outra_maquina(banco, dest, tmp_path):
    _snapshot_de(tmp_path, dest, 9)
    assert sync.status(banco, dest)["divergencia"] == "remoto_mais_novo"
    sync.pull(banco, dest, agora=T0)
    c = core.abrir(banco)
    evento(c)
    c.close()
    assert sync.status(banco, dest)["divergencia"] == "local_mais_novo"
    (dest.pasta / "LATEST.json").write_text(
        json.dumps(latest(dest) | {"maquina": "outra", "sha256": "1" * 64, "seq": 10})
    )
    c = core.abrir(banco)
    evento(c, 5)
    c.close()
    assert sync.status(banco, dest)["divergencia"] == "outra_maquina"


def test_status_com_remoto_inacessivel_reporta_sem_levantar(banco, aws, monkeypatch):
    monkeypatch.setenv("FAKE_AWS_FALHAR", "1")
    s = sync.status(banco, sync.DestinoS3("s3://bkt/repo"))
    assert s["divergencia"] == "remoto_inacessivel" and "ConnectTimeout" in s["erro"]


# ── doctor ──────────────────────────────────────────────────────────────────────────────────


def _cfg(intervalo: int = 60) -> SyncCfg:
    return SyncCfg("dir:/x", intervalo=intervalo)


def test_doctor_ok_quando_local_e_remoto_batem(banco, dest):
    sync.push(banco, dest, reter=5, agora=T0)
    v = sync.verificar(banco, dest, _cfg(), agora=T0)
    assert v.nome == "sync" and v.ok and not v.aviso


def test_doctor_avisa_banco_vazio_com_snapshot_remoto(tmp_path, dest):
    _snapshot_de(tmp_path, dest, 4)
    vazio = tmp_path / "v" / "state.db"
    core.abrir(vazio).close()
    v = sync.verificar(vazio, dest, _cfg(), agora=T0)
    assert v.aviso and "bifrost sync pull" in v.dica


def test_doctor_avisa_remoto_mais_novo(banco, dest, tmp_path):
    _snapshot_de(tmp_path, dest, 9)
    v = sync.verificar(banco, dest, _cfg(), agora=T0)
    assert v.aviso and "newer" in v.detalhe


def test_doctor_avisa_ultimo_envio_automatico_que_falhou(banco, dest):
    sync.push(banco, dest, reter=5, agora=T0)
    sync.registrar_tentativa(banco, ok=False, erro="sem rede", agora=T0)
    v = sync.verificar(banco, dest, _cfg(), agora=T0)
    assert v.aviso and "sem rede" in v.detalhe


def test_doctor_avisa_envio_pendente_alem_de_tres_intervalos(banco, dest):
    sync.push(banco, dest, reter=5, agora=T0)
    c = core.abrir(banco)
    evento(c)
    c.close()
    sync.registrar_tentativa(banco, ok=True, erro="", agora=T0)
    limite = T0 + timedelta(seconds=180)  # exatamente 3 intervalos: ainda não passou
    assert "3 intervals" not in sync.verificar(banco, dest, _cfg(60), agora=limite).detalhe
    v = sync.verificar(banco, dest, _cfg(60), agora=T0 + timedelta(seconds=181))
    assert v.aviso and "3 intervals" in v.detalhe


def test_doctor_nao_avisa_pendencia_dentro_de_tres_intervalos(banco, dest):
    sync.push(banco, dest, reter=5, agora=T0)
    c = core.abrir(banco)
    evento(c)
    c.close()
    sync.registrar_tentativa(banco, ok=True, erro="", agora=T0)
    v = sync.verificar(banco, dest, _cfg(60), agora=T0 + timedelta(seconds=180))
    assert "3 intervals" not in v.detalhe


# ── envio automático ────────────────────────────────────────────────────────────────────────


def test_tick_so_envia_quando_o_seq_mudou(banco, dest):
    auto = sync.EnvioAutomatico(banco, dest, reter=5, intervalo=60)
    assert auto.tick() is True  # nunca enviado: envia
    assert auto.tick() is False  # nada mudou
    c = core.abrir(banco)
    evento(c)
    c.close()
    assert auto.tick() is True
    assert latest(dest)["seq"] == 4


def test_tick_nunca_levanta_e_registra_a_falha(banco, aws, monkeypatch):
    monkeypatch.setenv("FAKE_AWS_FALHAR", "1")
    auto = sync.EnvioAutomatico(banco, sync.DestinoS3("s3://bkt/repo"), reter=5, intervalo=60)
    assert auto.tick() is False
    m = json.loads(banco.with_name("sync.json").read_text())
    assert m["tentativa"]["ok"] is False and "ConnectTimeout" in m["tentativa"]["erro"]


def test_tick_com_divergencia_nao_envia_e_registra(banco, dest, tmp_path):
    _snapshot_de(tmp_path, dest, 9)
    auto = sync.EnvioAutomatico(banco, dest, reter=5, intervalo=60)
    assert auto.tick() is False
    assert latest(dest)["seq"] == 9


def test_thread_envia_ao_iniciar_e_ao_parar_se_houver_pendencia(banco, dest):
    auto = sync.EnvioAutomatico(banco, dest, reter=5, intervalo=3600)
    auto.iniciar()
    auto.parar()
    assert latest(dest)["seq"] == 3
    c = core.abrir(banco)
    evento(c)
    c.close()
    auto2 = sync.EnvioAutomatico(banco, dest, reter=5, intervalo=3600)
    auto2.iniciar()
    auto2.parar()
    assert latest(dest)["seq"] == 4


def test_thread_do_intervalo_envia_a_mudanca_sem_esperar_o_encerramento(banco, dest):
    import time

    auto = sync.EnvioAutomatico(banco, dest, reter=5, intervalo=0.05)
    auto.iniciar()
    try:
        c = core.abrir(banco)
        evento(c, 2)
        c.close()
        for _ in range(100):
            if (dest.pasta / "LATEST.json").exists() and latest(dest)["seq"] == 5:
                break
            time.sleep(0.05)
        assert latest(dest)["seq"] == 5
    finally:
        auto.parar()


# ── CLI ─────────────────────────────────────────────────────────────────────────────────────


@pytest.fixture
def repo_sync(repo, tmp_path, banco):
    escrever(repo, f'[sync]\ndestino = "dir:{tmp_path / "remoto"}"\nnome = "r"\n')
    return repo


def rodar(capsys, repo, banco, *args):
    rc = cli.main(["--repo", str(repo), "--db", str(banco), *args])
    saida = capsys.readouterr()
    return rc, saida.out, saida.err


def test_cli_sync_push_status_pull(repo_sync, banco, capsys, tmp_path):
    rc, out, _ = rodar(capsys, repo_sync, banco, "sync", "push")
    assert rc == 0 and json.loads(out)["seq"] == 3
    rc, out, _ = rodar(capsys, repo_sync, banco, "sync", "status")
    assert rc == 0 and json.loads(out)["divergencia"] == "iguais"
    rc, out, _ = rodar(capsys, repo_sync, banco, "sync", "pull")
    assert rc == 0 and json.loads(out)["seq"] == 3


def test_cli_sync_recusa_divergencia_e_forcar_destrava(repo_sync, banco, capsys, tmp_path):
    rodar(capsys, repo_sync, banco, "sync", "push")
    c = core.abrir(banco)
    evento(c)
    c.close()
    rc, _, err = rodar(capsys, repo_sync, banco, "sync", "pull")
    assert rc == 1 and "has work" in err
    rc, out, _ = rodar(capsys, repo_sync, banco, "sync", "pull", "--forcar")
    assert rc == 0 and json.loads(out)["seq"] == 3


def test_cli_sync_sem_tabela_no_config_diz_como_ligar(repo, banco, capsys):
    rc, _, err = rodar(capsys, repo, banco, "sync", "status")
    assert rc == 1 and "[sync]" in err


def test_erro_de_sync_nao_quebra_bifrost_status(repo, banco, capsys, monkeypatch, tmp_path):
    escrever(repo, '[sync]\ndestino = "s3://bkt/repo"\n')
    so_git = tmp_path / "so-git"
    so_git.mkdir()
    (so_git / "git").symlink_to(shutil.which("git") or "git")
    monkeypatch.setenv("PATH", str(so_git))  # sem `aws`
    rc, _out, _ = rodar(capsys, repo, banco, "status")
    assert rc == 0
    rc, _, err = rodar(capsys, repo, banco, "sync", "push")
    assert rc == 1 and "aws" in err


def test_doctor_imprime_a_checagem_de_sync_so_quando_configurada(repo_sync, banco, capsys):
    rodar(capsys, repo_sync, banco, "sync", "push")
    _, out, _ = rodar(capsys, repo_sync, banco, "doctor")
    assert "sync" in [linha.split()[1] for linha in out.splitlines() if linha.split()[:1]]
