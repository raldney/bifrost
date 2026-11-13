"""Mirror of bifrost's state as versionable JSONL (`.bifrost/estado.jsonl`).

bifrost's database is local; without this, switching computers forces you to rebuild the queue and
mark the merged phases by hand. `exportar` writes phases, dependencies and reviews (stable order,
so the git diff stays readable); `importar` only adds what the database does not have yet and
brings the missing `merged_sha`. It is not a merge between two machines active at the same time:
it is for resuming, not for syncing two bifrost instances in parallel.
"""

import json
import sqlite3
from pathlib import Path
from typing import Any

from bifrost import core

ARQUIVO = Path(".bifrost") / "estado.jsonl"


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
    """Adds to the database what is missing; never overwrites an existing phase, edge or review."""
    if not arquivo.exists():
        raise core.ErroBifrost(f"{arquivo} does not exist")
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
