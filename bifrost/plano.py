"""The plan is the source of the queue: each unit is a ficha file with TOML front matter metadata.
The default file name pattern is `ut-*.md`, configurable in `fichas_glob` (`.bifrost/config.toml`).

`sincronizar` reads the fichas and registers/updates the phases in the database (the queue);
`tabela` returns each unit's state to go back into a section of the plan, between markers. There
is no separate seed: editing the ficha is editing the queue.

Front matter format (TOML between `+++` lines; the field names are a stable contract):

    +++
    id = "pjc-1.4"
    title = "Optional days off of the template"
    lane = "C"
    priority = 1
    depends_on = ["pjc-0.6"]
    touches = ["src/pacote/modulo.py"]
    +++

The keys are canonical in English; `titulo`, `depende_de`, `absorve`, `toca`, `raia`, `prioridade`
and `dono` are still read as aliases (see `bifrost.frontmatter`).
"""

import json
import re
import sqlite3
import time
from collections.abc import Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from bifrost import core, frontmatter
from bifrost.config import Config
from bifrost.log import registrar

MARCA_INICIO = "<!-- bifrost:fila:inicio -->"
MARCA_FIM = "<!-- bifrost:fila:fim -->"
CAMPOS = {
    "id", "title", "lane", "priority", "depends_on", "touches", "branch", "critica", "plano",
    "absorbs", "kind", "status", "owner", "area", "created_at", "updated_at", "plan",
}  # fmt: skip
OBRIGATORIOS = {"id", "title"}

_SELO = {
    "MERGED": "✅ merged",
    "IN_PROGRESS": "🔄 in progress",
    "IN_REVIEW": "👀 in review",
    "APPROVED": "☑️ approved (awaiting merge)",
    "CHANGES_REQUESTED": "🔁 being fixed",
    "BLOCKED": "⛔ blocked",
    "ABANDONED": "♻️ abandoned",
    "DROPPED": "🗑 dropped",
}


def _curto(id_: str) -> str:
    """The id without the plan prefix (`pjc-1.4` -> `1.4`), whatever the plan."""
    return id_.split("-", 1)[-1]


@dataclass(frozen=True, slots=True)
class Ficha:
    arquivo: Path
    id: str
    titulo: str
    raia: str | None
    prioridade: int
    depende_de: tuple[str, ...]
    toca: tuple[str, ...]
    branch: str | None
    critica: bool
    plano: str | None
    absorve: tuple[str, ...] = ()

    @property
    def fase(self) -> str:
        return _curto(self.id)


def _mensagem_front_matter(erro: str) -> str:
    if erro.startswith("invalid TOML ("):
        return f"invalid front matter ({erro.removeprefix('invalid TOML (')}"
    return "front matter without the closing '+++' line"


def ler_ficha(arquivo: Path) -> Ficha | None:
    """The ficha of a file, or None if it has no front matter (it is not a plan unit)."""
    meta, erro, _ = frontmatter.separar(arquivo.read_text(encoding="utf-8"))
    if erro is not None:
        raise core.ErroBifrost(f"{arquivo.name}: {_mensagem_front_matter(erro)}")
    if meta is None:
        return None
    norm = frontmatter.normalizar(meta)
    if norm.duplicados:
        novo, antigo = norm.duplicados[0]
        raise core.ErroBifrost(f"{arquivo.name}: duplicate field: {novo} and {antigo}")
    meta = norm.meta
    desconhecidos = set(meta) - CAMPOS
    if desconhecidos:
        raise core.ErroBifrost(f"{arquivo.name}: unknown field: {', '.join(sorted(desconhecidos))}")
    faltam = OBRIGATORIOS - set(meta)
    if faltam:
        raise core.ErroBifrost(f"{arquivo.name}: missing {', '.join(sorted(faltam))}")
    return Ficha(
        arquivo=arquivo, id=str(meta["id"]), titulo=str(meta["title"]), raia=meta.get("lane"),
        prioridade=int(meta.get("priority", 2)), depende_de=tuple(meta.get("depends_on", ())),
        toca=tuple(meta.get("touches", ())), branch=meta.get("branch"),
        critica=bool(meta.get("critica", False)), plano=meta.get("plano"),
        absorve=tuple(meta.get("absorbs", ())),
    )  # fmt: skip


def _natural(texto: str) -> list[tuple[int, str]]:
    """Natural order: 3.2 before 3.10 and 4.1r after 4.1."""
    return [(int(p), "") if p.isdigit() else (-1, p) for p in re.split(r"(\d+)", texto) if p]


def descobrir_specs(diretorio: Path, config: Config | None = None) -> list[Path]:
    """The specs folders next to the plan, by convention: `<x>/plans/<dir>` -> `<x>/specs/<area>/`
    (e.g. `docs/plans/unidades` -> `docs/specs/<area>/`).

    Without this, a `plan sync docs/plans/unidades` with no `--specs` would bring the old fichas
    (already absorbed) back as phases of the queue."""
    glob = (config or Config()).specs_glob
    raiz = diretorio.resolve().parent.parent / "specs"
    if not raiz.is_dir():
        return []
    return sorted(p for p in raiz.iterdir() if p.is_dir() and any(p.glob(glob)))


def _ler_arquivos(arquivos: list[Path]) -> list[Ficha]:
    fichas = [f for a in arquivos if (f := ler_ficha(a)) is not None]
    vistos: dict[str, Path] = {}
    for f in fichas:
        if f.id in vistos:
            raise core.ErroBifrost(
                f"duplicate id: {f.id} in {vistos[f.id].name} and {f.arquivo.name}"
            )
        vistos[f.id] = f.arquivo
    return fichas


def ler_fichas(
    diretorio: Path, specs: Path | Sequence[Path] | None = None, *, config: Config | None = None
) -> list[Ficha]:
    """The plan's units in natural order: `fichas_glob` and, if any, `specs_glob`.

    A spec overrides the ficha with the same id and **absorbs** other units: the absorbed ones
    leave the queue (the owning spec covers them) and whoever depended on them now depends on the
    owner. A duplicate id in the same directory is an error.
    """
    cfg = config or Config()
    fichas = {f.id: f for f in _ler_arquivos(sorted(diretorio.glob(cfg.fichas_glob)))}
    for pasta in [specs] if isinstance(specs, Path) else (specs or ()):
        fichas.update({f.id: f for f in _ler_arquivos(sorted(pasta.glob(cfg.specs_glob)))})
    dona = {a: f.id for f in fichas.values() for a in f.absorve}
    for a, d in dona.items():
        if d in dona or a == d:
            raise core.ErroBifrost(f"{a} and {d} absorb each other (mutually or in a chain)")
    for a, d in sorted(dona.items(), key=lambda kv: _natural(kv[0])):
        registrar(f"plan: {a} absorbed by {d} (leaves the queue)")
    unidades = [f for f in fichas.values() if f.id not in dona]
    for i, f in enumerate(unidades):
        deps = dict.fromkeys(dona.get(d, d) for d in f.depende_de if dona.get(d, d) != f.id)
        unidades[i] = replace(f, depende_de=tuple(deps))
    unidades.sort(key=lambda f: _natural(f.id))
    return unidades


def _instrucao(ficha: Ficha, comum: Path) -> str:
    doc = "spec" if ficha.arquivo.name.startswith("SPEC-") else "ficha"
    extra = f" It absorbs {', '.join(ficha.absorve)}: deliver everything on a single branch."
    extra = extra if ficha.absorve else ""
    return (
        f"Execute the unit described in the {doc} {ficha.arquivo}.{extra} First, read the "
        f"execution rules in {comum}. The {doc} and the rules are part of the plan and live in the "
        "fixed worktree of the integration branch: read them through that absolute path, even if "
        "your own worktree is older and does not have them."
    )


def sincronizar(  # noqa: PLR0913
    con: sqlite3.Connection,
    repo: Path,
    fichas: list[Ficha],
    *,
    base_branch: str,
    plano: str,
    comum: Path | None = None,
    config: Config | None = None,
) -> dict[str, Any]:
    """Registers/updates the fichas' phases (the queue) in the DB; phase state is untouched."""
    cfg = config or Config()
    if not fichas:
        raise core.ErroBifrost(f"no {cfg.fichas_glob} ficha with front matter in the directory")
    comum = comum or fichas[0].arquivo.parent / cfg.comum
    dados: list[dict[str, Any]] = []
    for f in fichas:
        prefixo, _, fase = f.id.partition("-")
        dados.append(
            {"id": f.id, "plan": prefixo, "phase": fase or f.id, "slug": f.arquivo.stem,
             "title": f.titulo, "instructions": _instrucao(f, comum), "base_branch": base_branch,
             "plan_path": f.plano or plano, "priority": f.prioridade, "critical": f.critica,
             "lane": f.raia, "touches": list(f.toca), "blocked_by": list(f.depende_de),
             **({"branch": f.branch} if f.branch else {})}
        )  # fmt: skip
    antes = {
        r["id"]: (
            r["title"],
            r["lane"],
            r["base_branch"],
            sorted(json.loads(r["touches"])),
            r["priority"],
        )
        for r in con.execute("SELECT id, title, lane, base_branch, touches, priority FROM phases")
    }
    deps_antes = {
        r["to_id"]: sorted(x["from_id"] for x in con.execute(
            "SELECT from_id FROM edges WHERE to_id=?", (r["to_id"],)))
        for r in con.execute("SELECT DISTINCT to_id FROM edges")
    }  # fmt: skip
    resumo = core.semear(con, repo, dados, fetch=False)
    novas: list[str] = []
    mudadas: list[str] = []
    for d in dados:
        ja = antes.get(d["id"])
        if ja is None:
            novas.append(d["id"])
            continue
        agora_ = (d["title"], d["lane"], d["base_branch"], sorted(d["touches"]), d["priority"])
        if ja != agora_ or deps_antes.get(d["id"], []) != sorted(d["blocked_by"]):
            mudadas.append(d["id"])
    registrar(
        f"sync: {len(dados)} phases | new {len(novas)} {novas or ''} | "
        f"updated {len(mudadas)} {mudadas or ''} | "
        f"unchanged {len(dados) - len(novas) - len(mudadas)}"
    )
    return {"fases": resumo["fases"], "novas": novas, "atualizadas": mudadas}


def podar(con: sqlite3.Connection, fichas: list[Ficha], agora: float | None = None) -> list[str]:
    """Deletes from the database the phases that left the plan (absorbed, discarded), in the plans
    the fichas cover. Never deletes a merged phase, one with a review or one in progress: those
    stay in the database."""
    t = time.time() if agora is None else agora
    no_plano = {f.id for f in fichas}
    prefixos = {f.id.partition("-")[0] for f in fichas}
    apagadas: list[str] = []
    with core.transacao(con):
        for r in con.execute("SELECT id, plan, merged_sha FROM phases").fetchall():
            if r["plan"] not in prefixos or r["id"] in no_plano or r["merged_sha"]:
                continue
            if con.execute("SELECT 1 FROM reviews WHERE phase_id=?", (r["id"],)).fetchone():
                continue
            if core.status_da_fase(con, r["id"], t) != "OPEN":
                continue
            con.execute("DELETE FROM edges WHERE from_id=? OR to_id=?", (r["id"], r["id"]))
            con.execute("DELETE FROM phases WHERE id=?", (r["id"],))
            apagadas.append(r["id"])
    return sorted(apagadas, key=_natural)


def _relativo(arquivo: Path) -> Path:
    """The path from `docs/` on, so the table does not carry the machine's path."""
    partes = arquivo.parts
    return Path(*partes[partes.index("docs") :]) if "docs" in partes else Path(arquivo.name)


def _estado(con: sqlite3.Connection, ficha: Ficha, agora: float) -> str:
    existe = con.execute("SELECT 1 FROM phases WHERE id=?", (ficha.id,)).fetchone()
    if existe is None:
        return "? not synced"
    st = core.status_da_fase(con, ficha.id, agora)
    if st != "OPEN":
        return _SELO[st]
    pendentes = core.bloqueios(con, ficha.id, agora)
    if pendentes:
        return "🔒 waits for " + ", ".join(_curto(p) for p in pendentes)
    return "⏳ queued"


def tabela(con: sqlite3.Connection, fichas: list[Ficha], agora: float | None = None) -> str:
    """The state table, to sit between the plan's markers."""
    t = time.time() if agora is None else agora
    linhas = ["| State | UT | Title | Lane | Depends on | Ficha |", "|---|---|---|---|---|---|"]
    for f in fichas:
        deps = ", ".join(_curto(d) for d in f.depende_de) or "-"
        rel = _relativo(f.arquivo)
        fase = f.fase + "".join(f" (+{_curto(a)})" for a in f.absorve)
        linhas.append(
            f"| {_estado(con, f, t)} | {fase} | {f.titulo} | {f.raia or '-'} | {deps} | `{rel}` |"
        )
    mescladas = sum(1 for f in fichas if _estado(con, f, t) == _SELO["MERGED"])
    linhas.append("")
    linhas.append(f"_{mescladas} of {len(fichas)} units merged._")
    return "\n".join(linhas)


def gravar_tabela(plano_md: Path, conteudo: str) -> bool:
    """Replaces what sits between the plan's markers. Returns True if the file changed."""
    texto = plano_md.read_text(encoding="utf-8")
    i, j = texto.find(MARCA_INICIO), texto.find(MARCA_FIM)
    if i < 0 or j < 0 or j < i:
        raise core.ErroBifrost(
            f"{plano_md.name}: the queue markers {MARCA_INICIO} and {MARCA_FIM} are missing"
        )
    novo = texto[: i + len(MARCA_INICIO)] + "\n" + conteudo + "\n" + texto[j:]
    if novo == texto:
        return False
    plano_md.write_text(novo, encoding="utf-8")
    return True


# The row label of the spec files is a contract with the repositories that own them.
_ESTADO_SPEC = re.compile(r"^\|\s*\*\*Estado\*\*\s*\|\s*([^|]+?)\s*\|", re.MULTILINE)


def indice(
    con: sqlite3.Connection, raiz: Path, agora: float | None = None, *, config: Config | None = None
) -> str:
    """The index of all the specs in `raiz/<area>/SPEC-*.md`: area, spec state and phase state."""
    t = time.time() if agora is None else agora
    linhas = [
        "| Area | Spec | Title | Spec state | Phase in bifrost | Absorbs |",
        "|---|---|---|---|---|---|",
    ]
    total = 0
    for pasta in sorted(p for p in raiz.iterdir() if p.is_dir()):
        for arq in sorted(
            pasta.glob((config or Config()).specs_glob), key=lambda a: _natural(a.stem)
        ):
            f = ler_ficha(arq)
            if f is None:
                continue
            m = _ESTADO_SPEC.search(arq.read_text(encoding="utf-8"))
            ficha = replace(f, arquivo=arq)
            linhas.append(
                f"| {pasta.name} | [{arq.stem}]({pasta.name}/{arq.name}) | {f.titulo} | "
                f"{m.group(1) if m else '-'} | {_estado(con, ficha, t)} | "
                f"{', '.join(_curto(a) for a in f.absorve) or '-'} |"
            )
            total += 1
    linhas += ["", f"_{total} specs._"]
    return "\n".join(linhas)
