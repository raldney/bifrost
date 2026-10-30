"""Espelho do estado do ponte em JSONL versionável (`.ponte/estado.jsonl`).

O banco do ponte é local; sem isso, trocar de computador obriga a refazer a fila e a marcar as fases
mescladas à mão. `exportar` grava fases, dependências e reviews (ordem estável, para o diff do
git ficar legível); `importar` só acrescenta o que o banco ainda não tem e traz o `merged_sha` que
faltava. Não é uma junção entre duas máquinas ativas ao mesmo tempo: serve para retomar, não para
sincronizar dois ponte em paralelo.
"""

import json
import sqlite3
from pathlib import Path
from typing import Any

from ponte import core

ARQUIVO = Path(".ponte") / "estado.jsonl"


def _linhas(con: sqlite3.Connection) -> list[dict[str, Any]]:
    saida: list[dict[str, Any]] = []
    for r in con.execute("SELECT * FROM phases ORDER BY id"):
        saida.append({"t": "phase", **{k: r[k] for k in r.keys() if k != "worktree"}})  # noqa: SIM118
    saida += [
        {"t": "edge", **dict(r)}
        for r in con.execute("SELECT * FROM edges ORDER BY from_id, to_id, relation")
    ]
    saida += [{"t": "review", **dict(r)} for r in con.execute("SELECT * FROM reviews ORDER BY id")]
    return saida


def exportar(con: sqlite3.Connection, arquivo: Path) -> int:
    linhas = _linhas(con)
    arquivo.parent.mkdir(parents=True, exist_ok=True)
    arquivo.write_text(
        "".join(json.dumps(x, ensure_ascii=False, sort_keys=True) + "\n" for x in linhas),
        encoding="utf-8",
    )
    return len(linhas)


def _inserir(con: sqlite3.Connection, tabela: str, d: dict[str, Any]) -> bool:
    cols = ", ".join(d)
    marcas = ", ".join("?" for _ in d)
    return (
        con.execute(
            f"INSERT OR IGNORE INTO {tabela}({cols}) VALUES({marcas})", tuple(d.values())
        ).rowcount
        > 0
    )


def importar(con: sqlite3.Connection, arquivo: Path) -> dict[str, int]:
    """Acrescenta ao banco o que falta; nunca sobrescreve fase, dependência ou review existentes."""
    if not arquivo.exists():
        raise core.ErroPonte(f"{arquivo} não existe")
    novos = {"phase": 0, "edge": 0, "review": 0, "merged_sha": 0}
    linhas = [json.loads(x) for x in arquivo.read_text(encoding="utf-8").splitlines() if x.strip()]
    with core.transacao(con):
        for ordem in ("phase", "edge", "review"):
            for d in (x for x in linhas if x["t"] == ordem):
                d = {k: v for k, v in d.items() if k != "t"}
                if _inserir(
                    con, {"phase": "phases", "edge": "edges", "review": "reviews"}[ordem], d
                ):
                    novos[ordem] += 1
                elif ordem == "phase" and d.get("merged_sha"):
                    n = con.execute(
                        "UPDATE phases SET merged_sha=? WHERE id=? AND merged_sha IS NULL",
                        (d["merged_sha"], d["id"]),
                    ).rowcount
                    novos["merged_sha"] += n
    return novos
