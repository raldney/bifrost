"""Native sync of the state database (`[sync]` in `.bifrost/config.toml`).

The database lives outside git, per machine. `push` uploads a consistent snapshot
(`sqlite3.Connection.backup`, gzip) to a destination (`s3://bucket/prefix` through the `aws` CLI, or
`dir:/path`); `pull` restores it. One writer at a time: both directions refuse when they would throw
work away, unless `forcar`. The sync is best-effort: the automatic sender never raises.
"""

import contextlib
import gzip
import hashlib
import json
import os
import re
import shutil
import socket
import sqlite3
import subprocess
import tempfile
import threading
from abc import ABC, abstractmethod
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from bifrost import core
from bifrost.conectar import Verificacao
from bifrost.config import SyncCfg
from bifrost.erros import ErroBifrost
from bifrost.log import registrar

LATEST = "LATEST.json"
VERSAO = 1
PADRAO_SNAPSHOT = re.compile(r"state-\d{8}T\d{6}Z\.db\.gz")
PAGINAS_POR_ETAPA = 16
TIMEOUT_AWS_S = 300


def _objeto_json(texto: str) -> dict[str, Any]:
    """Parses a JSON object (ValueError for anything else)."""
    dado: dict[str, Any] = json.loads(texto)
    if type(dado) is not dict:
        raise ValueError("not a JSON object")
    return dado


class ErroSync(ErroBifrost):
    def __init__(self, mensagem: str, *, codigo: str = "SYNC_FAILED") -> None:
        super().__init__(mensagem, codigo=codigo)


# ── destinations ────────────────────────────────────────────────────────────────────────────


class Destino(ABC):
    @abstractmethod
    def enviar(self, origem: Path, nome: str) -> None: ...

    @abstractmethod
    def baixar(self, nome: str, destino: Path) -> None: ...

    @abstractmethod
    def listar(self) -> list[str]: ...

    @abstractmethod
    def apagar(self, nome: str) -> None: ...

    def ler_latest(self) -> dict[str, Any] | None:
        if LATEST not in self.listar():
            return None
        with tempfile.TemporaryDirectory() as t:
            arq = Path(t) / LATEST
            self.baixar(LATEST, arq)
            try:
                meta = _objeto_json(arq.read_text(encoding="utf-8"))
            except ValueError as e:
                raise ErroSync(
                    f"{LATEST} at the destination is not a valid JSON object ({e})"
                ) from e
        if not {"seq", "sha256", "arquivo"} <= set(meta):
            raise ErroSync(f"{LATEST} at the destination is missing fields (seq, sha256, arquivo)")
        return meta


class DestinoDir(Destino):
    def __init__(self, pasta: Path) -> None:
        self.pasta = pasta

    def enviar(self, origem: Path, nome: str) -> None:
        try:
            self.pasta.mkdir(parents=True, exist_ok=True)
            tmp = self.pasta / f".{nome}.parcial"
            shutil.copyfile(origem, tmp)
            os.replace(tmp, self.pasta / nome)  # the file appears whole or not at all
        except OSError as e:
            raise ErroSync(f"could not write {nome} to {self.pasta}: {e}") from e

    def baixar(self, nome: str, destino: Path) -> None:
        try:
            shutil.copyfile(self.pasta / nome, destino)
        except OSError as e:
            raise ErroSync(f"could not read {nome} from {self.pasta}: {e}") from e

    def listar(self) -> list[str]:
        if not self.pasta.is_dir():
            return []
        return sorted(p.name for p in self.pasta.iterdir() if p.is_file() and p.name[0] != ".")

    def apagar(self, nome: str) -> None:
        try:
            (self.pasta / nome).unlink(missing_ok=True)
        except OSError as e:
            raise ErroSync(f"could not delete {nome} from {self.pasta}: {e}") from e


class DestinoS3(Destino):
    """`aws s3` as a subprocess: argument list, never a shell; the prefix is passed as data."""

    def __init__(self, uri: str) -> None:
        self.base = uri.rstrip("/")

    def _aws(self, *args: str) -> subprocess.CompletedProcess[str]:
        try:
            return subprocess.run(
                ["aws", "s3", *args], capture_output=True, text=True, check=False,
                timeout=TIMEOUT_AWS_S,
            )  # fmt: skip
        except FileNotFoundError as e:
            raise ErroSync(
                "the `aws` CLI was not found in PATH: install it (or use a `dir:` destination)"
            ) from e
        except subprocess.TimeoutExpired as e:
            raise ErroSync(f"`aws s3 {args[0]}` timed out after {TIMEOUT_AWS_S}s") from e

    def _exigir(self, *args: str) -> subprocess.CompletedProcess[str]:
        r = self._aws(*args)
        if r.returncode != 0:
            detalhe = (r.stderr.strip() or r.stdout.strip() or f"exit code {r.returncode}")[-300:]
            raise ErroSync(f"`aws s3 {args[0]}` failed: {detalhe}")
        return r

    def enviar(self, origem: Path, nome: str) -> None:
        self._exigir("cp", "--only-show-errors", str(origem), f"{self.base}/{nome}")

    def baixar(self, nome: str, destino: Path) -> None:
        self._exigir("cp", "--only-show-errors", f"{self.base}/{nome}", str(destino))

    def listar(self) -> list[str]:
        r = self._aws("ls", f"{self.base}/")
        if r.returncode == 1 and not r.stdout.strip() and not r.stderr.strip():
            return []  # `aws s3 ls` on an empty prefix: exit 1 with no output
        if r.returncode != 0:
            raise ErroSync(f"`aws s3 ls` failed: {(r.stderr.strip() or r.stdout.strip())[-300:]}")
        return sorted(
            partes[-1] for x in r.stdout.splitlines() if len(partes := x.split(maxsplit=3)) == 4
        )

    def apagar(self, nome: str) -> None:
        self._exigir("rm", "--only-show-errors", f"{self.base}/{nome}")


def chave_do_repo(repo: Path, cfg: SyncCfg) -> str:
    """Stable repository key at the destination: `nome`, else the slug of the `origin` URL, else
    the folder name. Not the state path's hash: it must be the same on every machine."""
    if cfg.nome:
        return cfg.nome
    r = subprocess.run(
        ["git", "-C", str(repo), "remote", "get-url", "origin"],
        capture_output=True, text=True, check=False,
    )  # fmt: skip
    url = r.stdout.strip().rstrip("/").removesuffix(".git") if r.returncode == 0 else ""
    ultimo = re.split(r"[/:]", url)[-1] if url else ""
    slug = re.sub(r"[^a-z0-9._-]+", "-", ultimo.lower()).strip("-.")
    return slug or core.nome_do_repo(repo)


def abrir_destino(cfg: SyncCfg, chave: str) -> Destino:
    if cfg.destino.startswith("s3://"):
        return DestinoS3(f"{cfg.destino.rstrip('/')}/{chave}")
    return DestinoDir(Path(cfg.destino[len("dir:") :]) / chave)


# ── local state ─────────────────────────────────────────────────────────────────────────────


def _agora(agora: datetime | None) -> datetime:
    return agora or datetime.now(UTC)


def _iso(t: datetime) -> str:
    return t.strftime("%Y-%m-%dT%H:%M:%SZ")


def _exigir_banco(banco: Path) -> None:
    if not banco.is_file():
        raise ErroSync(f"no local state at {banco}", codigo="SYNC_NO_STATE")


def seq_local(banco: Path) -> int:
    """Highest id of the `events` table: the write position of this database."""
    _exigir_banco(banco)
    con = sqlite3.connect(banco, timeout=10)
    try:
        return int(con.execute("SELECT coalesce(max(id), 0) FROM events").fetchone()[0])
    finally:
        con.close()


def _fases(banco: Path) -> int:
    con = sqlite3.connect(banco, timeout=10)
    try:
        return int(con.execute("SELECT count(*) FROM phases").fetchone()[0])
    finally:
        con.close()


def _arquivo_marcador(banco: Path) -> Path:
    return banco.with_name("sync.json")


def _ler_marcador(banco: Path) -> dict[str, Any]:
    try:
        return _objeto_json(_arquivo_marcador(banco).read_text(encoding="utf-8"))
    except OSError, ValueError:
        return {}


def _sub(dado: dict[str, Any], chave: str) -> dict[str, Any]:
    sub: dict[str, Any] = dado.get(chave) or {}
    return sub


def _gravar_marcador(banco: Path, **campos: Any) -> None:
    dado = _ler_marcador(banco) | campos
    tmp = _arquivo_marcador(banco).with_suffix(".tmp")
    tmp.write_text(json.dumps(dado, ensure_ascii=False, indent=1), encoding="utf-8")
    os.replace(tmp, _arquivo_marcador(banco))


def registrar_tentativa(banco: Path, *, ok: bool, erro: str, agora: datetime | None = None) -> None:
    """Outcome of the last automatic send, read by `bifrost doctor`."""
    t = _iso(_agora(agora))
    extra = {"ultimo_ok": t} if ok else {}
    _gravar_marcador(banco, tentativa={"quando": t, "ok": ok, "erro": erro}, **extra)


def _maquina() -> str:
    return socket.gethostname()


# ── snapshot ────────────────────────────────────────────────────────────────────────────────


def criar_snapshot(
    banco: Path,
    pasta: Path,
    *,
    agora: datetime | None = None,
    durante_backup: Callable[[], None] | None = None,
) -> tuple[Path, dict[str, Any]]:
    """Consistent copy (backup API: safe with WAL and with writers running), gzipped. Returns the
    file and the `LATEST.json` content that describes it. `durante_backup` runs between backup
    steps (tests write to the database there)."""
    _exigir_banco(banco)
    t = _agora(agora)
    pasta.mkdir(parents=True, exist_ok=True)
    cru = pasta / "snapshot.db"
    origem = sqlite3.connect(banco, timeout=10)
    copia = sqlite3.connect(cru)

    def passo(_estado: int, _restam: int, _total: int) -> None:
        if durante_backup:
            durante_backup()

    try:
        origem.backup(copia, pages=PAGINAS_POR_ETAPA, progress=passo if durante_backup else None)
        seq = int(copia.execute("SELECT coalesce(max(id), 0) FROM events").fetchone()[0])
    finally:
        copia.close()
        origem.close()
    nome = f"state-{t.strftime('%Y%m%dT%H%M%SZ')}.db.gz"
    arquivo = pasta / nome
    with cru.open("rb") as f, gzip.open(arquivo, "wb") as g:
        shutil.copyfileobj(f, g)
    cru.unlink()
    meta = {
        "versao": VERSAO, "quando": _iso(t), "maquina": _maquina(),
        "escritor": os.environ.get("BIFROST_AGENT") or f"pid:{os.getpid()}",
        "seq": seq, "sha256": hashlib.sha256(arquivo.read_bytes()).hexdigest(), "arquivo": nome,
    }  # fmt: skip
    return arquivo, meta


# ── divergence rules ────────────────────────────────────────────────────────────────────────


def _de_outra_maquina_depois_do_sync(remoto: dict[str, Any], marcador: dict[str, Any]) -> bool:
    visto = _sub(marcador, "remoto").get("sha256")
    return remoto.get("sha256") != visto and remoto.get("maquina") != _maquina()


def _classificar(local_seq: int, remoto: dict[str, Any] | None, marcador: dict[str, Any]) -> str:
    if remoto is None:
        return "sem_remoto"
    if remoto["seq"] > local_seq:
        return "remoto_mais_novo"
    if _de_outra_maquina_depois_do_sync(remoto, marcador):
        return "outra_maquina"
    return "local_mais_novo" if remoto["seq"] < local_seq else "iguais"


# ── push / pull / status ────────────────────────────────────────────────────────────────────


def push(
    banco: Path,
    destino: Destino,
    *,
    reter: int,
    forcar: bool = False,
    agora: datetime | None = None,
) -> dict[str, Any]:
    local_seq = seq_local(banco)
    remoto = destino.ler_latest()
    marcador = _ler_marcador(banco)
    if remoto is not None and not forcar:
        estado = _classificar(local_seq, remoto, marcador)
        if estado == "remoto_mais_novo":
            raise ErroSync(
                f"push refused: the remote snapshot is newer (seq {remoto['seq']} > local "
                f"{local_seq}). Run `bifrost sync pull` first, or `bifrost sync push --forcar` to "
                "overwrite it",
                codigo="SYNC_DIVERGED",
            )
        if estado == "outra_maquina":
            raise ErroSync(
                f"push refused: the remote was written by another machine "
                f"({remoto.get('maquina')}) after this one's last pull/push. "
                "Run `bifrost sync pull` (or `bifrost sync push --forcar` to overwrite it)",
                codigo="SYNC_DIVERGED",
            )
    with tempfile.TemporaryDirectory() as t:
        arquivo, meta = criar_snapshot(banco, Path(t), agora=agora)
        destino.enviar(arquivo, arquivo.name)  # the snapshot first, LATEST.json last
        latest = Path(t) / LATEST
        latest.write_text(json.dumps(meta, ensure_ascii=False, indent=1), encoding="utf-8")
        destino.enviar(latest, LATEST)
    ts = meta["quando"]
    _gravar_marcador(banco, seq=meta["seq"], remoto=meta, ultimo_ok=ts)
    resultado = {k: meta[k] for k in ("arquivo", "seq", "sha256", "quando")}
    resultado["apagados"], resultado["aviso"] = _reter(destino, reter)
    return resultado


def _reter(destino: Destino, reter: int) -> tuple[list[str], str | None]:
    """Deletes the oldest snapshots beyond `reter`. A failure here does not undo the push."""
    try:
        nomes = sorted(n for n in destino.listar() if PADRAO_SNAPSHOT.fullmatch(n))
        velhos = nomes[: max(0, len(nomes) - reter)]
        for n in velhos:
            destino.apagar(n)
    except ErroBifrost as e:
        return [], f"retention failed: {e}"
    return velhos, None


def pull(
    banco: Path, destino: Destino, *, forcar: bool = False, agora: datetime | None = None
) -> dict[str, Any]:
    remoto = destino.ler_latest()
    if remoto is None:
        raise ErroSync("nothing to pull: the destination has no snapshot yet")
    nome = str(remoto["arquivo"])
    if not PADRAO_SNAPSHOT.fullmatch(nome):
        raise ErroSync(f"{LATEST} names an unexpected file ({nome!r}); refusing to download it")
    local_seq = seq_local(banco) if banco.is_file() else 0
    if not forcar and local_seq > remoto["seq"]:
        raise ErroSync(
            f"pull refused: the local database has work the snapshot does not (seq {local_seq} > "
            f"{remoto['seq']}). Run `bifrost sync push` first, or `bifrost sync pull --forcar` to "
            "replace it (the current one is kept as state.db.antes-pull-*)",
            codigo="SYNC_DIVERGED",
        )
    banco.parent.mkdir(parents=True, exist_ok=True)
    novo = banco.with_name(f".{banco.name}.novo-{os.getpid()}")
    try:
        with tempfile.TemporaryDirectory() as t:
            baixado = Path(t) / nome
            destino.baixar(nome, baixado)
            if hashlib.sha256(baixado.read_bytes()).hexdigest() != remoto["sha256"]:
                raise ErroSync(
                    f"{nome}: sha256 does not match {LATEST}; nothing was replaced",
                    codigo="SYNC_CHECKSUM",
                )
            _descompactar(baixado, novo)
        backup = _guardar_atual(banco, _agora(agora))
        os.replace(novo, banco)
        for sufixo in ("-wal", "-shm"):  # stale WAL of the old database must not meet the new one
            banco.with_name(banco.name + sufixo).unlink(missing_ok=True)
    finally:
        novo.unlink(missing_ok=True)
    _gravar_marcador(banco, seq=remoto["seq"], remoto=remoto)
    return {"arquivo": nome, "seq": remoto["seq"], "sha256": remoto["sha256"],
            "backup": str(backup) if backup else None}  # fmt: skip


def _descompactar(origem: Path, destino: Path) -> None:
    try:
        with gzip.open(origem, "rb") as g, destino.open("wb") as f:
            shutil.copyfileobj(g, f)
        con = sqlite3.connect(destino)
        try:
            ok = con.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        finally:
            con.close()
    except (OSError, EOFError, sqlite3.Error) as e:
        raise ErroSync(f"the snapshot could not be restored: {e}", codigo="SYNC_CHECKSUM") from e
    if not ok:
        raise ErroSync("the snapshot failed the integrity check", codigo="SYNC_CHECKSUM")


def _guardar_atual(banco: Path, t: datetime) -> Path | None:
    if not banco.is_file():
        return None
    copia = banco.with_name(f"{banco.name}.antes-pull-{t.strftime('%Y%m%dT%H%M%S')}")
    origem = sqlite3.connect(banco, timeout=10)
    destino = sqlite3.connect(copia)
    try:
        origem.backup(destino)
    finally:
        destino.close()
        origem.close()
    return copia


def status(banco: Path, destino: Destino) -> dict[str, Any]:
    """Local x remote. Never raises on a remote failure: it reports it."""
    existe = banco.is_file()
    local = {"existe": existe, "seq": seq_local(banco) if existe else 0,
             "fases": _fases(banco) if existe else 0}  # fmt: skip
    try:
        remoto = destino.ler_latest()
    except ErroBifrost as e:
        return {"local": local, "remoto": None, "divergencia": "remoto_inacessivel", "erro": str(e)}
    marcador = _ler_marcador(banco)
    return {
        "local": local,
        "remoto": {k: remoto.get(k) for k in ("seq", "quando", "maquina", "escritor", "arquivo")}
        if remoto else None,
        "divergencia": _classificar(local["seq"], remoto, marcador),
        "ultimo_envio_automatico": marcador.get("tentativa"),
    }  # fmt: skip


# ── doctor ──────────────────────────────────────────────────────────────────────────────────


def verificar(
    banco: Path, destino: Destino, cfg: SyncCfg, *, agora: datetime | None = None
) -> Verificacao:
    nome = "sync"
    s = status(banco, destino)
    local, div = _sub(s, "local"), str(s["divergencia"])
    remoto = _sub(s, "remoto")  # empty = no snapshot at the destination
    marcador = _ler_marcador(banco)
    tentativa = _sub(marcador, "tentativa")

    def aviso(detalhe: str, dica: str) -> Verificacao:
        return Verificacao(nome, True, detalhe, dica, aviso=True)

    if div == "remoto_inacessivel":
        return aviso(f"remote unreachable: {s['erro']}"[:200], "check the destination and `aws`")
    if tentativa and not tentativa.get("ok"):
        return aviso(
            f"last automatic push failed: {tentativa.get('erro')}"[:200], "bifrost sync push"
        )
    if local["fases"] == 0 and remoto:
        return aviso(
            "the local database is empty but a remote snapshot exists", "bifrost sync pull"
        )
    if div == "remoto_mais_novo":
        return aviso(f"remote is newer (seq {remoto['seq']} > local {local['seq']})",
                     "bifrost sync pull")  # fmt: skip
    if div == "outra_maquina":
        return aviso(f"remote was written by another machine ({remoto['maquina']}) since "
                     "the last sync", "bifrost sync pull")  # fmt: skip
    if div == "sem_remoto":
        return aviso("no snapshot at the destination yet", "bifrost sync push")
    if div == "local_mais_novo" and cfg.intervalo > 0 and marcador.get("ultimo_ok"):
        ultimo = datetime.strptime(marcador["ultimo_ok"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC)
        if (_agora(agora) - ultimo).total_seconds() > 3 * cfg.intervalo:
            return aviso("unsent changes for more than 3 intervals", "bifrost sync push")
    detalhe = (
        f"local and remote match (seq {local['seq']})"
        if div == "iguais"
        else (f"local is ahead (seq {local['seq']} > {remoto['seq']}): next push is due")
    )
    return Verificacao(nome, True, detalhe)


# ── automatic sender ────────────────────────────────────────────────────────────────────────


class EnvioAutomatico:
    """Daemon thread: every `intervalo` seconds, pushes if the write position changed. One more
    push when it stops. It never raises: a failure is logged and recorded for `bifrost doctor`."""

    def __init__(self, banco: Path, destino: Destino, *, reter: int, intervalo: float) -> None:
        self.banco, self.destino, self.reter, self.intervalo = banco, destino, reter, intervalo
        self._parar = threading.Event()
        self._trava = threading.Lock()
        self._thread: threading.Thread | None = None

    def tick(self) -> bool:
        """True when a push happened."""
        with self._trava:
            try:
                seq = seq_local(self.banco)
                if seq == 0 or seq == _ler_marcador(self.banco).get("seq"):
                    return False  # nothing to back up / nothing changed since the last sync
                push(self.banco, self.destino, reter=self.reter)
                registrar_tentativa(self.banco, ok=True, erro="")
                return True
            except Exception as e:  # best effort: the sync must never take bifrost down
                registrar(f"sync: automatic push failed: {e}")
                with contextlib.suppress(OSError):
                    registrar_tentativa(self.banco, ok=False, erro=str(e)[:300])
                return False

    def _laco(self) -> None:
        while not self._parar.wait(self.intervalo):
            self.tick()

    def iniciar(self) -> None:
        self._thread = threading.Thread(target=self._laco, name="bifrost-sync", daemon=True)
        self._thread.start()

    def parar(self) -> None:
        self._parar.set()
        if self._thread is not None:
            self._thread.join(timeout=30)
        self.tick()
