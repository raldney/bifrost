"""Durable project memory: short facts that hold for the next sessions (`remember`/`prime`).

bifrost's database is local; for the memory to survive on another computer it is mirrored in a JSONL
versioned in the repository (`.bifrost/memoria.jsonl`). Each fact has a content-based id (the same
fact said twice is just one) and, when two copies are merged, the most recent edit wins. Deleting
leaves a tombstone, so the removal reaches the other machine too.
"""

import hashlib
import json
import sqlite3
import time
from pathlib import Path
from typing import Any

from bifrost import core

ARQUIVO = Path(".bifrost") / "memoria.jsonl"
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
    """Stores a fact (or reactivates the same deleted fact). Returns the id."""
    texto = texto.strip()
    if not texto:
        raise core.ErroBifrost("the fact is empty")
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
        raise core.ErroBifrost(f"there is no fact '{mid}'")


def fatos(con: sqlite3.Connection) -> list[dict[str, Any]]:
    _abrir(con)
    rows = con.execute(
        "SELECT id, text, tag, author, updated_at FROM memories WHERE deleted=0 "
        "ORDER BY COALESCE(tag, ''), updated_at"
    ).fetchall()
    return [dict(r) for r in rows]


def exportar(con: sqlite3.Connection, arquivo: Path) -> int:
    """Writes the JSONL (sorted by id, tombstones included: the git diff stays stable)."""
    _abrir(con)
    rows = con.execute("SELECT * FROM memories ORDER BY id").fetchall()
    arquivo.parent.mkdir(parents=True, exist_ok=True)
    arquivo.write_text(
        "".join(json.dumps(dict(r), ensure_ascii=False) + "\n" for r in rows), encoding="utf-8"
    )
    return len(rows)


def importar(con: sqlite3.Connection, arquivo: Path) -> int:
    """Merges the JSONL into the database: per id, the larger `updated_at` wins. Returns changes."""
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
            raise core.ErroBifrost(f"{arquivo.name}:{n}: invalid line ({e})") from e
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
    """Brings in what came via git and sends back what is local (before/after each write)."""
    arq = repo / ARQUIVO
    importar(con, arq)
    exportar(con, arq)


def prime(con: sqlite3.Connection, repo: Path) -> str:
    """The context for opening a session: the facts by tag and the queue state."""
    sincronizar(con, repo)
    linhas = ["# Project memory", ""]
    atual: str | None = "\0"
    for f in fatos(con):
        if f["tag"] != atual:
            atual = f["tag"]
            linhas += ["", f"## {atual or 'general'}"]
        linhas.append(f"- {f['text']} (`{f['id']}`)")
    if len(linhas) == 2:
        linhas.append('_No facts stored yet (`bifrost remember "..."`)._')
    st = core.status(con)
    linhas += ["", "## Queue", f"- merged: {st['mescladas']}"]
    return "\n".join(linhas)
