"""Memória durável do projeto: fatos curtos que valem para as próximas sessões (`remember`/`prime`).

O banco do ponte é local; para a memória sobreviver a outro computador ela é espelhada num JSONL
versionado no repositório (`.ponte/memoria.jsonl`). Cada fato tem id por conteúdo (o mesmo fato
dito duas vezes é um só) e, ao juntar duas cópias, vence a edição mais recente. Apagar deixa uma
lápide, para a remoção também chegar à outra máquina.
"""

import hashlib
import json
import sqlite3
import time
from pathlib import Path
from typing import Any

from ponte import core

ARQUIVO = Path(".ponte") / "memoria.jsonl"
_ESQUEMA = """
CREATE TABLE IF NOT EXISTS memories (
    id TEXT PRIMARY KEY, text TEXT NOT NULL, tag TEXT, author TEXT,
    updated_at REAL NOT NULL, deleted INTEGER NOT NULL DEFAULT 0
);
"""


def _id(texto: str) -> str:
    return hashlib.sha1(" ".join(texto.split()).lower().encode()).hexdigest()[:8]


def _abrir(con: sqlite3.Connection) -> None:
    con.executescript(_ESQUEMA)


def lembrar(
    con: sqlite3.Connection, texto: str, *, tag: str | None = None, autor: str | None = None,
    agora: float | None = None,
) -> str:  # fmt: skip
    """Guarda um fato (ou reativa o mesmo fato apagado). Devolve o id."""
    texto = texto.strip()
    if not texto:
        raise core.ErroPonte("o fato está vazio")
    _abrir(con)
    mid = _id(texto)
    t = time.time() if agora is None else agora
    con.execute(
        "INSERT INTO memories(id, text, tag, author, updated_at, deleted) VALUES(?,?,?,?,?,0) "
        "ON CONFLICT(id) DO UPDATE SET text=excluded.text, tag=excluded.tag, "
        "author=excluded.author, updated_at=excluded.updated_at, deleted=0",
        (mid, texto, tag, autor, t),
    )
    return mid


def esquecer(con: sqlite3.Connection, mid: str, agora: float | None = None) -> None:
    _abrir(con)
    t = time.time() if agora is None else agora
    n = con.execute(
        "UPDATE memories SET deleted=1, updated_at=? WHERE id=? AND deleted=0", (t, mid)
    ).rowcount
    if not n:
        raise core.ErroPonte(f"não há fato '{mid}'")


def fatos(con: sqlite3.Connection) -> list[dict[str, Any]]:
    _abrir(con)
    rows = con.execute(
        "SELECT id, text, tag, author, updated_at FROM memories WHERE deleted=0 "
        "ORDER BY COALESCE(tag, ''), updated_at"
    ).fetchall()
    return [dict(r) for r in rows]


def exportar(con: sqlite3.Connection, arquivo: Path) -> int:
    """Grava o JSONL (ordenado por id, lápides incluídas: o diff no git fica estável)."""
    _abrir(con)
    rows = con.execute("SELECT * FROM memories ORDER BY id").fetchall()
    arquivo.parent.mkdir(parents=True, exist_ok=True)
    arquivo.write_text(
        "".join(json.dumps(dict(r), ensure_ascii=False) + "\n" for r in rows), encoding="utf-8"
    )
    return len(rows)


def importar(con: sqlite3.Connection, arquivo: Path) -> int:
    """Junta o JSONL ao banco: por id, vence o `updated_at` maior. Devolve quantos mudaram."""
    _abrir(con)
    if not arquivo.exists():
        return 0
    mudou = 0
    for n, linha in enumerate(arquivo.read_text(encoding="utf-8").splitlines(), 1):
        if not linha.strip():
            continue
        try:
            d = json.loads(linha)
            args = (d["id"], d["text"], d.get("tag"), d.get("author"),
                    float(d["updated_at"]), int(bool(d.get("deleted"))))  # fmt: skip
        except (ValueError, KeyError, TypeError) as e:
            raise core.ErroPonte(f"{arquivo.name}:{n}: linha inválida ({e})") from e
        cur = con.execute(
            "INSERT INTO memories(id, text, tag, author, updated_at, deleted) VALUES(?,?,?,?,?,?) "
            "ON CONFLICT(id) DO UPDATE SET text=excluded.text, tag=excluded.tag, "
            "author=excluded.author, updated_at=excluded.updated_at, deleted=excluded.deleted "
            "WHERE excluded.updated_at > memories.updated_at",
            args,
        )
        mudou += cur.rowcount
    return mudou


def sincronizar(con: sqlite3.Connection, repo: Path) -> None:
    """Traz o que veio pelo git e devolve o que é local: chamado antes e depois de cada escrita."""
    arq = repo / ARQUIVO
    importar(con, arq)
    exportar(con, arq)


def prime(con: sqlite3.Connection, repo: Path) -> str:
    """O contexto para abrir uma sessão: os fatos por tag e o estado da fila."""
    sincronizar(con, repo)
    linhas = ["# Memória do projeto", ""]
    atual: str | None = "\0"
    for f in fatos(con):
        if f["tag"] != atual:
            atual = f["tag"]
            linhas += ["", f"## {atual or 'geral'}"]
        linhas.append(f"- {f['text']} (`{f['id']}`)")
    if len(linhas) == 2:
        linhas.append('_Nenhum fato guardado ainda (`ponte remember "..."`)._')
    st = core.status(con)
    linhas += ["", "## Fila", f"- mescladas: {st['mescladas']}"]
    return "\n".join(linhas)
