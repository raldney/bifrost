"""Mirror of bifrost's state as versionable JSONL (`.bifrost/state.jsonl`).

bifrost's database is local; without this, switching computers forces you to rebuild the queue and
mark the merged phases by hand. `export_jsonl` writes phases, dependencies, reviews, plans and
requests to the owner (stable order, so the git diff stays readable); `import_jsonl` only adds
what the database does not have yet and brings the missing `merged_sha`. It is not a merge
between two machines active at the same time: it is for resuming, not for syncing two bifrost
instances in parallel.
"""

import json
import sqlite3
from pathlib import Path
from typing import Any

from bifrost import core

FILE = Path(".bifrost") / "state.jsonl"
LEGACY_FILE = Path(".bifrost") / "estado.jsonl"  # read when `FILE` does not exist yet


def read_path(repo: Path) -> Path:
    """The file to read: `FILE`, or the old name while the new one does not exist."""
    legacy = repo / LEGACY_FILE
    return legacy if not (repo / FILE).exists() and legacy.exists() else repo / FILE


# the worktree path, the slot and the claiming session belong to this machine, not to the plan
_LOCAL = ("worktree", "slot", "claimed_session")


def _lines(con: sqlite3.Connection) -> list[dict[str, Any]]:
    output: list[dict[str, Any]] = []
    for r in con.execute("SELECT * FROM phases ORDER BY id"):
        output.append({"t": "phase", **{k: r[k] for k in r.keys() if k not in _LOCAL}})  # noqa: SIM118
    output += [
        {"t": "edge", **dict(r)}
        for r in con.execute("SELECT * FROM edges ORDER BY from_id, to_id, relation")
    ]
    for kind, table in (("review", "reviews"), ("plan", "plans"), ("request", "requests")):
        output += [
            {"t": kind, **dict(r)} for r in con.execute(f"SELECT * FROM {table} ORDER BY id")
        ]
    return output


_TABLES = {
    "phase": "phases", "edge": "edges", "review": "reviews", "plan": "plans",
    "request": "requests",
}  # fmt: skip


def export_jsonl(con: sqlite3.Connection, file: Path) -> int:
    lines = _lines(con)
    file.parent.mkdir(parents=True, exist_ok=True)
    file.write_text(
        "".join(json.dumps(x, ensure_ascii=False, sort_keys=True) + "\n" for x in lines),
        encoding="utf-8",
    )
    return len(lines)


def _insert(con: sqlite3.Connection, table: str, d: dict[str, Any]) -> bool:
    cols = ", ".join(d)
    marks = ", ".join("?" for _ in d)
    return (
        con.execute(
            f"INSERT OR IGNORE INTO {table}({cols}) VALUES({marks})", tuple(d.values())
        ).rowcount
        > 0
    )


def _imported_as_merged(con: sqlite3.Connection, phase: dict[str, Any]) -> None:
    """The mirror carries no date of the merge, and there is no repository here to ask."""
    core.note_merged(con, phase["id"], phase["merged_sha"], via="state_import", merged_at=None)


def import_jsonl(con: sqlite3.Connection, file: Path) -> dict[str, int]:
    """Adds to the database what is missing; never overwrites an existing phase, edge, review,
    plan or request. Without the plans, a phase with an approved plan would be asked for it again
    on the other machine."""
    if not file.exists():
        raise core.BifrostError(f"{file} does not exist")
    added = {**dict.fromkeys(_TABLES, 0), "merged_sha": 0}
    lines = [json.loads(x) for x in file.read_text(encoding="utf-8").splitlines() if x.strip()]
    with core.transaction(con):
        for order in _TABLES:
            for d in (x for x in lines if x["t"] == order):
                d = {k: v for k, v in d.items() if k != "t" and k not in _LOCAL}
                if _insert(con, _TABLES[order], d):
                    added[order] += 1
                    if order == "phase" and d.get("merged_sha"):
                        _imported_as_merged(con, d)
                elif order == "phase":
                    if d.get("merged_sha"):
                        n = con.execute(
                            "UPDATE phases SET merged_sha=? WHERE id=? AND merged_sha IS NULL",
                            (d["merged_sha"], d["id"]),
                        ).rowcount
                        added["merged_sha"] += n
                        if n:
                            _imported_as_merged(con, d)
                    if d.get("pr_url"):
                        con.execute(
                            "UPDATE phases SET pr_url=?, pr_sha=? WHERE id=? AND pr_url IS NULL",
                            (d["pr_url"], d.get("pr_sha"), d["id"]),
                        )
    core.repair_stacked_bases(con)
    return added
