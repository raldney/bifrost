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
from bifrost.core import BifrostError
from tests.conftest import git, phase
from tests.test_config import escrever

T0 = datetime(2026, 1, 1, 12, 0, 0, tzinfo=UTC)


def evento(con: sqlite3.Connection, n: int = 1, tamanho: int = 10) -> None:
    for _ in range(n):
        con.execute("INSERT INTO events (ts, kind, data) VALUES (1.0, 'x', ?)", ("y" * tamanho,))


@pytest.fixture
def db(tmp_path: Path):
    c = core.open_db(tmp_path / "local" / "state.db")
    phase(c, "a")
    evento(c, 3)
    c.close()
    return tmp_path / "local" / "state.db"


@pytest.fixture
def dest(tmp_path: Path) -> sync.DirDestination:
    return sync.DirDestination(tmp_path / "remoto" / "repo")


def seq_de(path: Path) -> int:
    c = sqlite3.connect(path)
    try:
        return c.execute("SELECT coalesce(max(id),0) FROM events").fetchone()[0]
    finally:
        c.close()


def latest(dest: sync.DirDestination) -> dict:
    return json.loads((dest.folder / "LATEST.json").read_text())


def mudar_marcador(db: Path, **field_names) -> None:
    file_path = db.with_name("sync.json")
    data = json.loads(file_path.read_text())
    data.update(field_names)
    file_path.write_text(json.dumps(data))


# ── snapshot ────────────────────────────────────────────────────────────────────────────────


def test_snapshot_e_consistente_mesmo_com_escrita_durante_o_backup(tmp_path):
    path = tmp_path / "s.db"
    c = core.open_db(path)
    evento(c, 600, tamanho=1000)  # ~600 KB: o backup roda em várias etapas
    escritor = core.open_db(path)
    vezes = []

    def escrever_no_meio() -> None:
        if not vezes:
            evento(escritor, 50, tamanho=1000)
        vezes.append(1)

    file_path, meta = sync.create_snapshot(
        path, tmp_path / "tmp", now=T0, during_backup=escrever_no_meio
    )
    assert len(vezes) > 1  # houve mais de uma etapa: a escrita caiu no meio do backup
    copy = tmp_path / "copia.db"
    copy.write_bytes(gzip.decompress(file_path.read_bytes()))
    con = sqlite3.connect(copy)
    assert con.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    n, maior = con.execute("SELECT count(*), max(id) FROM events").fetchone()
    assert n == maior == meta["seq"]  # o snapshot é um instante só: sem buracos


def test_snapshot_tem_nome_com_data_e_metadados(db, tmp_path):
    file_path, meta = sync.create_snapshot(db, tmp_path / "t", now=T0)
    assert file_path.name == "state-20260101T120000Z.db.gz"
    assert meta["arquivo"] == file_path.name and meta["versao"] == 1
    assert meta["seq"] == 3 and meta["sha256"] == hashlib.sha256(file_path.read_bytes()).hexdigest()
    assert meta["maquina"] and meta["escritor"]
    assert meta["quando"] == "2026-01-01T12:00:00Z"


def test_snapshot_de_banco_inexistente_e_erro_claro(tmp_path):
    with pytest.raises(BifrostError, match="no local state"):
        sync.create_snapshot(tmp_path / "nao.db", tmp_path / "t", now=T0)


# ── push no destino dir: ────────────────────────────────────────────────────────────────────


def test_push_grava_snapshot_e_latest_e_o_latest_por_ultimo(db, dest):
    order: list[str] = []

    class Gravador(sync.DirDestination):
        def send(self, source: Path, name: str) -> None:
            order.append(name)
            super().send(source, name)

    d = Gravador(dest.folder)
    r = sync.push(db, d, keep=30, now=T0)
    assert order == ["state-20260101T120000Z.db.gz", "LATEST.json"]
    assert latest(d)["arquivo"] == "state-20260101T120000Z.db.gz" and latest(d)["seq"] == 3
    assert r["seq"] == 3 and r["arquivo"] == "state-20260101T120000Z.db.gz"


def test_push_retem_so_os_n_mais_novos(db, dest):
    for i in range(4):
        sync.push(db, dest, keep=2, now=T0 + timedelta(minutes=i), force=True)
    names = sorted(n for n in dest.list_names() if n.startswith("state-"))
    assert names == ["state-20260101T120200Z.db.gz", "state-20260101T120300Z.db.gz"]


def test_push_com_reter_igual_ao_total_nao_apaga(db, dest):
    for i in range(2):
        sync.push(db, dest, keep=2, now=T0 + timedelta(minutes=i), force=True)
    assert len([n for n in dest.list_names() if n.startswith("state-")]) == 2


# ── trava do push: seq ──────────────────────────────────────────────────────────────────────


def _remoto_com_seq(
    db: Path, dest: sync.DirDestination, tmp_path: Path, seq: int, name: str = "outro"
) -> None:
    outro = tmp_path / name / "state.db"
    c = core.open_db(outro)
    evento(c, seq)
    c.close()
    sync.push(outro, dest, keep=5, now=T0, force=True)


def test_push_recusa_quando_o_remoto_tem_seq_maior(db, dest, tmp_path):
    _remoto_com_seq(db, dest, tmp_path, 4)  # local = 3
    with pytest.raises(BifrostError, match="sync pull") as e:
        sync.push(db, dest, keep=5, now=T0 + timedelta(minutes=1))
    assert e.value.code == "SYNC_DIVERGED"


def test_push_aceita_seq_igual_e_seq_menor(db, dest, tmp_path):
    _remoto_com_seq(db, dest, tmp_path, 3)  # igual
    sync.push(db, dest, keep=5, now=T0 + timedelta(minutes=1))
    _remoto_com_seq(db, dest, tmp_path, 2, "menor")  # menor
    sync.push(db, dest, keep=5, now=T0 + timedelta(minutes=2))
    assert latest(dest)["seq"] == 3


# ── trava do push: outra máquina depois do último sync ──────────────────────────────────────


def test_push_recusa_remoto_escrito_por_outra_maquina_apos_o_ultimo_sync(db, dest):
    sync.push(db, dest, keep=5, now=T0)
    meta = latest(dest) | {"maquina": "outra-maquina", "sha256": "0" * 64}
    (dest.folder / "LATEST.json").write_text(json.dumps(meta))
    with pytest.raises(BifrostError, match="another machine") as e:
        sync.push(db, dest, keep=5, now=T0 + timedelta(minutes=1))
    assert e.value.code == "SYNC_DIVERGED"


def test_push_aceita_remoto_de_outra_maquina_que_esta_no_marcador(db, dest):
    sync.push(db, dest, keep=5, now=T0)
    meta = latest(dest) | {"maquina": "outra-maquina"}
    (dest.folder / "LATEST.json").write_text(json.dumps(meta))
    sync.push(db, dest, keep=5, now=T0 + timedelta(minutes=1))  # sha igual ao do marcador


def test_push_recusa_remoto_de_outra_maquina_sem_marcador_nenhum(db, dest, tmp_path):
    _remoto_com_seq(db, dest, tmp_path, 3)
    meta = latest(dest) | {"maquina": "outra-maquina"}
    (dest.folder / "LATEST.json").write_text(json.dumps(meta))
    with pytest.raises(BifrostError, match="another machine"):
        sync.push(db, dest, keep=5, now=T0 + timedelta(minutes=1))


def test_push_forcar_ignora_as_duas_travas(db, dest, tmp_path):
    _remoto_com_seq(db, dest, tmp_path, 9)
    sync.push(db, dest, keep=5, now=T0 + timedelta(minutes=1), force=True)
    assert latest(dest)["seq"] == 3


# ── pull ────────────────────────────────────────────────────────────────────────────────────


def _snapshot_de(tmp_path: Path, dest: sync.DirDestination, seq: int, name: str = "m") -> Path:
    source = tmp_path / name / "state.db"
    c = core.open_db(source)
    phase(c, "remota")
    evento(c, seq)
    c.close()
    sync.push(source, dest, keep=5, now=T0, force=True)
    return source


def test_pull_restaura_o_banco_e_guarda_o_antigo(db, dest, tmp_path):
    _snapshot_de(tmp_path, dest, 5)
    r = sync.pull(db, dest, now=T0)
    assert seq_de(db) == 5
    c = core.open_db(db)
    assert c.execute("SELECT id FROM phases").fetchone()[0] == "remota"
    c.close()
    before = db.with_name("state.db.antes-pull-20260101T120000")
    assert before.exists() and seq_de(before) == 3
    assert r["seq"] == 5 and r["backup"] == str(before)


def test_pull_recusa_quando_o_local_tem_seq_maior(db, dest, tmp_path):
    _snapshot_de(tmp_path, dest, 2)  # local = 3
    with pytest.raises(BifrostError, match="has work") as e:
        sync.pull(db, dest, now=T0)
    assert e.value.code == "SYNC_DIVERGED"
    assert seq_de(db) == 3


def test_pull_aceita_seq_igual_e_seq_menor_do_local(db, dest, tmp_path):
    _snapshot_de(tmp_path, dest, 3)  # igual
    sync.pull(db, dest, now=T0)
    _snapshot_de(tmp_path, dest, 8, name="m2")  # local (3) < 8
    sync.pull(db, dest, now=T0 + timedelta(seconds=1))
    assert seq_de(db) == 8


def test_pull_forcar_substitui_mesmo_com_trabalho_local(db, dest, tmp_path):
    _snapshot_de(tmp_path, dest, 1)
    sync.pull(db, dest, now=T0, force=True)
    assert seq_de(db) == 1


def test_pull_em_maquina_nova_nao_precisa_de_backup(tmp_path, dest):
    _snapshot_de(tmp_path, dest, 4)
    new = tmp_path / "nova" / "state.db"
    r = sync.pull(new, dest, now=T0)
    assert seq_de(new) == 4 and r["backup"] is None
    assert not list(new.parent.glob("*.antes-pull-*"))


def test_pull_com_checksum_corrompido_nao_substitui_nada(db, dest, tmp_path):
    _snapshot_de(tmp_path, dest, 5)
    file_path = dest.folder / latest(dest)["arquivo"]
    file_path.write_bytes(file_path.read_bytes() + b"lixo")
    with pytest.raises(BifrostError, match="sha256") as e:
        sync.pull(db, dest, now=T0)
    assert e.value.code == "SYNC_CHECKSUM"
    assert seq_de(db) == 3
    assert not list(db.parent.glob("*.antes-pull-*"))
    assert sorted(p.name for p in db.parent.iterdir() if p.name.startswith(".")) == []


def test_pull_remove_wal_e_shm_antigos_so_depois_de_trocar(dest, tmp_path):
    _snapshot_de(tmp_path, dest, 5)
    db = tmp_path / "nova" / "state.db"  # sem banco: nada abre/limpa o WAL velho antes
    db.parent.mkdir()
    wal, shm = db.with_name("state.db-wal"), db.with_name("state.db-shm")
    wal.write_bytes(b"velho")
    shm.write_bytes(b"velho")
    sync.pull(db, dest, now=T0)
    assert not wal.exists() and not shm.exists()
    assert seq_de(db) == 5


def test_pull_sem_snapshot_remoto_diz_o_que_fazer(db, dest):
    with pytest.raises(BifrostError, match="nothing to pull"):
        sync.pull(db, dest, now=T0)


def test_pull_recusa_nome_de_arquivo_fora_do_padrao(db, dest, tmp_path):
    _snapshot_de(tmp_path, dest, 5)
    (dest.folder / "LATEST.json").write_text(json.dumps(latest(dest) | {"arquivo": "../x.db.gz"}))
    with pytest.raises(BifrostError, match="unexpected"):
        sync.pull(db, dest, now=T0)


def test_push_e_pull_atualizam_o_marcador(db, dest, tmp_path):
    sync.push(db, dest, keep=5, now=T0)
    m = json.loads(db.with_name("sync.json").read_text())
    assert m["remoto"]["sha256"] == latest(dest)["sha256"] and m["seq"] == 3
    _snapshot_de(tmp_path, dest, 7)
    sync.pull(db, dest, now=T0 + timedelta(seconds=1))
    m = json.loads(db.with_name("sync.json").read_text())
    assert m["remoto"]["sha256"] == latest(dest)["sha256"] and m["seq"] == 7


# ── chave estável do repositório ────────────────────────────────────────────────────────────


def test_chave_usa_nome_configurado_primeiro(repo):
    assert sync.repo_key(repo, SyncCfg("dir:/x", nome="fixo")) == "fixo"


def test_chave_deriva_do_remote_origin(repo):
    git(repo, "remote", "set-url", "origin", "git@github.com:org/Meu_Repo.git")
    assert sync.repo_key(repo, SyncCfg("dir:/x")) == "meu_repo"


def test_chave_sem_origin_cai_no_nome_da_pasta(tmp_path):
    folder = tmp_path / "meu-projeto"
    folder.mkdir()
    git(folder, "init", "-q")
    assert sync.repo_key(folder, SyncCfg("dir:/x")) == "meu-projeto"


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


def test_s3_push_e_pull_ida_e_volta_pelo_aws_falso(db, aws, tmp_path):
    d = sync.S3Destination("s3://bkt/pre fixo;rm -rf/repo")  # prefixo é dado, não shell
    sync.push(db, d, keep=5, now=T0)
    nova = tmp_path / "nova" / "state.db"
    sync.pull(nova, d, now=T0)
    assert seq_de(nova) == 3
    chamadas = aws()
    assert all(c[0] == "s3" for c in chamadas)
    envios = [c[-1] for c in chamadas if c[1] == "cp" and not c[-2].startswith("s3://")]
    assert envios[-1] == "s3://bkt/pre fixo;rm -rf/repo/LATEST.json"  # LATEST por último
    assert envios[0].endswith(".db.gz")


def test_s3_retencao_apaga_os_mais_velhos_com_aws_rm(db, aws, tmp_path):
    d = sync.S3Destination("s3://bkt/repo")
    for i in range(3):
        sync.push(db, d, keep=1, now=T0 + timedelta(minutes=i), force=True)
    rms = [c for c in aws() if c[1] == "rm"]
    assert [c[-1] for c in rms] == [
        "s3://bkt/repo/state-20260101T120000Z.db.gz",
        "s3://bkt/repo/state-20260101T120100Z.db.gz",
    ]
    restantes = sorted(p.name for p in (tmp_path / "s3" / "bkt" / "repo").iterdir())
    assert restantes == ["LATEST.json", "state-20260101T120200Z.db.gz"]


def test_s3_sem_snapshot_no_prefixo_vazio_e_nada_a_baixar(db, aws):
    assert sync.S3Destination("s3://bkt/vazio").read_latest() is None


def test_aws_ausente_vira_mensagem_clara(db, monkeypatch, tmp_path):
    monkeypatch.setenv("PATH", str(tmp_path / "sem-nada"))
    with pytest.raises(BifrostError, match="aws") as e:
        sync.push(db, sync.S3Destination("s3://bkt/repo"), keep=5, now=T0)
    assert e.value.code == "SYNC_FAILED"


def test_erro_de_rede_do_aws_vira_mensagem_com_o_texto_do_aws(db, aws, monkeypatch):
    monkeypatch.setenv("FAKE_AWS_FALHAR", "1")
    with pytest.raises(BifrostError, match="ConnectTimeout") as e:
        sync.push(db, sync.S3Destination("s3://bkt/repo"), keep=5, now=T0)
    assert e.value.code == "SYNC_FAILED"


# ── status ──────────────────────────────────────────────────────────────────────────────────


def test_status_sem_remoto(db, dest):
    s = sync.status(db, dest)
    assert s["divergencia"] == "sem_remoto" and s["local"]["seq"] == 3 and s["remoto"] is None


def test_status_iguais_depois_do_push(db, dest):
    sync.push(db, dest, keep=5, now=T0)
    s = sync.status(db, dest)
    assert s["divergencia"] == "iguais" and s["remoto"]["seq"] == 3


def test_status_remoto_mais_novo_local_mais_novo_e_outra_maquina(db, dest, tmp_path):
    _snapshot_de(tmp_path, dest, 9)
    assert sync.status(db, dest)["divergencia"] == "remoto_mais_novo"
    sync.pull(db, dest, now=T0)
    c = core.open_db(db)
    evento(c)
    c.close()
    assert sync.status(db, dest)["divergencia"] == "local_mais_novo"
    (dest.folder / "LATEST.json").write_text(
        json.dumps(latest(dest) | {"maquina": "outra", "sha256": "1" * 64, "seq": 10})
    )
    c = core.open_db(db)
    evento(c, 5)
    c.close()
    assert sync.status(db, dest)["divergencia"] == "outra_maquina"


def test_status_com_remoto_inacessivel_reporta_sem_levantar(db, aws, monkeypatch):
    monkeypatch.setenv("FAKE_AWS_FALHAR", "1")
    s = sync.status(db, sync.S3Destination("s3://bkt/repo"))
    assert s["divergencia"] == "remoto_inacessivel" and "ConnectTimeout" in s["erro"]


# ── doctor ──────────────────────────────────────────────────────────────────────────────────


def _cfg(interval: int = 60) -> SyncCfg:
    return SyncCfg("dir:/x", intervalo=interval)


def test_doctor_ok_quando_local_e_remoto_batem(db, dest):
    sync.push(db, dest, keep=5, now=T0)
    v = sync.verify(db, dest, _cfg(), now=T0)
    assert v.name == "sync" and v.ok and not v.warning


def test_doctor_avisa_banco_vazio_com_snapshot_remoto(tmp_path, dest):
    _snapshot_de(tmp_path, dest, 4)
    vazio = tmp_path / "v" / "state.db"
    core.open_db(vazio).close()
    v = sync.verify(vazio, dest, _cfg(), now=T0)
    assert v.warning and "bifrost sync pull" in v.hint


def test_doctor_avisa_remoto_mais_novo(db, dest, tmp_path):
    _snapshot_de(tmp_path, dest, 9)
    v = sync.verify(db, dest, _cfg(), now=T0)
    assert v.warning and "newer" in v.detail


def test_doctor_avisa_ultimo_envio_automatico_que_falhou(db, dest):
    sync.push(db, dest, keep=5, now=T0)
    sync.record_attempt(db, ok=False, error="sem rede", now=T0)
    v = sync.verify(db, dest, _cfg(), now=T0)
    assert v.warning and "sem rede" in v.detail


def test_doctor_avisa_envio_pendente_alem_de_tres_intervalos(db, dest):
    sync.push(db, dest, keep=5, now=T0)
    c = core.open_db(db)
    evento(c)
    c.close()
    sync.record_attempt(db, ok=True, error="", now=T0)
    limit = T0 + timedelta(seconds=180)  # exatamente 3 intervalos: ainda não passou
    assert "3 intervals" not in sync.verify(db, dest, _cfg(60), now=limit).detail
    v = sync.verify(db, dest, _cfg(60), now=T0 + timedelta(seconds=181))
    assert v.warning and "3 intervals" in v.detail


def test_doctor_nao_avisa_pendencia_dentro_de_tres_intervalos(db, dest):
    sync.push(db, dest, keep=5, now=T0)
    c = core.open_db(db)
    evento(c)
    c.close()
    sync.record_attempt(db, ok=True, error="", now=T0)
    v = sync.verify(db, dest, _cfg(60), now=T0 + timedelta(seconds=180))
    assert "3 intervals" not in v.detail


# ── envio automático ────────────────────────────────────────────────────────────────────────


def test_tick_so_envia_quando_o_seq_mudou(db, dest):
    auto = sync.AutoPusher(db, dest, keep=5, interval=60)
    assert auto.tick() is True  # nunca enviado: envia
    assert auto.tick() is False  # nada mudou
    c = core.open_db(db)
    evento(c)
    c.close()
    assert auto.tick() is True
    assert latest(dest)["seq"] == 4


def test_tick_nunca_levanta_e_registra_a_falha(db, aws, monkeypatch):
    monkeypatch.setenv("FAKE_AWS_FALHAR", "1")
    auto = sync.AutoPusher(db, sync.S3Destination("s3://bkt/repo"), keep=5, interval=60)
    assert auto.tick() is False
    m = json.loads(db.with_name("sync.json").read_text())
    assert m["tentativa"]["ok"] is False and "ConnectTimeout" in m["tentativa"]["erro"]


def test_tick_com_divergencia_nao_envia_e_registra(db, dest, tmp_path):
    _snapshot_de(tmp_path, dest, 9)
    auto = sync.AutoPusher(db, dest, keep=5, interval=60)
    assert auto.tick() is False
    assert latest(dest)["seq"] == 9


def test_thread_envia_ao_iniciar_e_ao_parar_se_houver_pendencia(db, dest):
    auto = sync.AutoPusher(db, dest, keep=5, interval=3600)
    auto.start()
    auto.stop()
    assert latest(dest)["seq"] == 3
    c = core.open_db(db)
    evento(c)
    c.close()
    auto2 = sync.AutoPusher(db, dest, keep=5, interval=3600)
    auto2.start()
    auto2.stop()
    assert latest(dest)["seq"] == 4


def test_thread_do_intervalo_envia_a_mudanca_sem_esperar_o_encerramento(db, dest):
    import time

    auto = sync.AutoPusher(db, dest, keep=5, interval=0.05)
    auto.start()
    try:
        c = core.open_db(db)
        evento(c, 2)
        c.close()
        for _ in range(100):
            if (dest.folder / "LATEST.json").exists() and latest(dest)["seq"] == 5:
                break
            time.sleep(0.05)
        assert latest(dest)["seq"] == 5
    finally:
        auto.stop()


# ── CLI ─────────────────────────────────────────────────────────────────────────────────────


@pytest.fixture
def repo_sync(repo, tmp_path, db):
    escrever(repo, f'[sync]\ndestino = "dir:{tmp_path / "remoto"}"\nnome = "r"\n')
    return repo


def rodar(capsys, repo, db, *args):
    rc = cli.main(["--repo", str(repo), "--db", str(db), *args])
    output = capsys.readouterr()
    return rc, output.out, output.err


def test_cli_sync_push_status_pull(repo_sync, db, capsys, tmp_path):
    rc, out, _ = rodar(capsys, repo_sync, db, "sync", "push")
    assert rc == 0 and json.loads(out)["seq"] == 3
    rc, out, _ = rodar(capsys, repo_sync, db, "sync", "status")
    assert rc == 0 and json.loads(out)["divergencia"] == "iguais"
    rc, out, _ = rodar(capsys, repo_sync, db, "sync", "pull")
    assert rc == 0 and json.loads(out)["seq"] == 3


def test_cli_sync_recusa_divergencia_e_forcar_destrava(repo_sync, db, capsys, tmp_path):
    rodar(capsys, repo_sync, db, "sync", "push")
    c = core.open_db(db)
    evento(c)
    c.close()
    rc, _, err = rodar(capsys, repo_sync, db, "sync", "pull")
    assert rc == 1 and "has work" in err
    rc, out, _ = rodar(capsys, repo_sync, db, "sync", "pull", "--forcar")
    assert rc == 0 and json.loads(out)["seq"] == 3


def test_cli_sync_sem_tabela_no_config_diz_como_ligar(repo, db, capsys):
    rc, _, err = rodar(capsys, repo, db, "sync", "status")
    assert rc == 1 and "[sync]" in err


def test_erro_de_sync_nao_quebra_bifrost_status(repo, db, capsys, monkeypatch, tmp_path):
    escrever(repo, '[sync]\ndestino = "s3://bkt/repo"\n')
    so_git = tmp_path / "so-git"
    so_git.mkdir()
    (so_git / "git").symlink_to(shutil.which("git") or "git")
    monkeypatch.setenv("PATH", str(so_git))  # sem `aws`
    rc, _out, _ = rodar(capsys, repo, db, "status")
    assert rc == 0
    rc, _, err = rodar(capsys, repo, db, "sync", "push")
    assert rc == 1 and "aws" in err


def test_doctor_imprime_a_checagem_de_sync_so_quando_configurada(repo_sync, db, capsys):
    rodar(capsys, repo_sync, db, "sync", "push")
    _, out, _ = rodar(capsys, repo_sync, db, "doctor")
    assert "sync" in [line.split()[1] for line in out.splitlines() if line.split()[:1]]
