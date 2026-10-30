"""O plano é a fonte da fila: cada unidade é um arquivo de ficha com metadados em front matter TOML.
O padrão do nome é `ut-*.md`, configurável em `fichas_glob` (`.ponte/config.toml`).

`sincronizar` lê as fichas e cadastra/atualiza as fases no banco (a fila); `tabela` devolve o estado
de cada unidade para voltar a uma seção do plano, entre marcadores. Não há seed separado:
editar a ficha é editar a fila.

Formato do front matter (TOML entre linhas `+++`):

    +++
    id = "pjc-1.4"
    titulo = "Pontos facultativos do template"
    raia = "C"
    prioridade = 1
    depende_de = ["pjc-0.6"]
    toca = ["src/pacote/modulo.py"]
    +++
"""

import json
import re
import sqlite3
import time
import tomllib
from collections.abc import Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from ponte import core
from ponte.config import Config
from ponte.log import registrar

MARCA_INICIO = "<!-- ponte:fila:inicio -->"
MARCA_FIM = "<!-- ponte:fila:fim -->"
_CAMPOS = {
    "id", "titulo", "raia", "prioridade", "depende_de", "toca", "branch", "critica", "plano",
    "absorve",
}  # fmt: skip
_OBRIGATORIOS = {"id", "titulo"}

_SELO = {
    "MERGED": "✅ mesclada",
    "IN_PROGRESS": "🔄 em andamento",
    "IN_REVIEW": "👀 em review",
    "APPROVED": "☑️ aprovada (aguarda merge)",
    "CHANGES_REQUESTED": "🔁 em correção",
    "BLOCKED": "⛔ bloqueada",
    "ABANDONED": "♻️ abandonada",
}


def _curto(id_: str) -> str:
    """O id sem o prefixo do plano (`pjc-1.4` -> `1.4`), seja qual for o plano."""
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


def ler_ficha(arquivo: Path) -> Ficha | None:
    """A ficha de um arquivo, ou None se ele não tem front matter (não é uma unidade do plano)."""
    texto = arquivo.read_text(encoding="utf-8")
    if not texto.startswith("+++\n"):
        return None
    fim = texto.find("\n+++\n", 4)
    if fim < 0:
        raise core.ErroPonte(f"{arquivo.name}: front matter sem a linha de fechamento '+++'")
    try:
        meta: dict[str, Any] = tomllib.loads(texto[4:fim])
    except tomllib.TOMLDecodeError as e:
        raise core.ErroPonte(f"{arquivo.name}: front matter inválido ({e})") from e
    desconhecidos = set(meta) - _CAMPOS
    if desconhecidos:
        raise core.ErroPonte(
            f"{arquivo.name}: campo desconhecido: {', '.join(sorted(desconhecidos))}"
        )
    faltam = _OBRIGATORIOS - set(meta)
    if faltam:
        raise core.ErroPonte(f"{arquivo.name}: falta {', '.join(sorted(faltam))}")
    return Ficha(
        arquivo=arquivo, id=str(meta["id"]), titulo=str(meta["titulo"]), raia=meta.get("raia"),
        prioridade=int(meta.get("prioridade", 2)), depende_de=tuple(meta.get("depende_de", ())),
        toca=tuple(meta.get("toca", ())), branch=meta.get("branch"),
        critica=bool(meta.get("critica", False)), plano=meta.get("plano"),
        absorve=tuple(meta.get("absorve", ())),
    )  # fmt: skip


def _natural(texto: str) -> list[tuple[int, str]]:
    """Ordem natural: 3.2 antes de 3.10 e 4.1r depois de 4.1."""
    return [(int(p), "") if p.isdigit() else (-1, p) for p in re.split(r"(\d+)", texto) if p]


def descobrir_specs(diretorio: Path, config: Config | None = None) -> list[Path]:
    """As pastas de specs ao lado do plano, por convenção: `<x>/plans/<dir>` -> `<x>/specs/<área>/`
    (ex.: `docs/plans/unidades` -> `docs/specs/<área>/`).

    Sem isso, um `plan sync docs/plans/unidades` sem `--specs` traria de volta as fichas antigas
    (já absorvidas) como fases da fila."""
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
            raise core.ErroPonte(f"id repetido: {f.id} em {vistos[f.id].name} e {f.arquivo.name}")
        vistos[f.id] = f.arquivo
    return fichas


def ler_fichas(
    diretorio: Path, specs: Path | Sequence[Path] | None = None, *, config: Config | None = None
) -> list[Ficha]:
    """As unidades do plano em ordem natural: `fichas_glob` e, se houver, `specs_glob`.

    A spec manda na ficha de mesmo id e **absorve** outras unidades: as absorvidas saem da fila
    (a spec dona as cobre) e quem dependia delas passa a depender da dona. Id repetido no mesmo
    diretório é erro.
    """
    cfg = config or Config()
    fichas = {f.id: f for f in _ler_arquivos(sorted(diretorio.glob(cfg.fichas_glob)))}
    for pasta in [specs] if isinstance(specs, Path) else (specs or ()):
        fichas.update({f.id: f for f in _ler_arquivos(sorted(pasta.glob(cfg.specs_glob)))})
    dona = {a: f.id for f in fichas.values() for a in f.absorve}
    for a, d in dona.items():
        if d in dona or a == d:
            raise core.ErroPonte(f"{a} e {d} se absorvem (mutuamente ou em cadeia)")
    for a, d in sorted(dona.items(), key=lambda kv: _natural(kv[0])):
        registrar(f"plano: {a} absorvida por {d} (sai da fila)")
    unidades = [f for f in fichas.values() if f.id not in dona]
    for i, f in enumerate(unidades):
        deps = dict.fromkeys(dona.get(d, d) for d in f.depende_de if dona.get(d, d) != f.id)
        unidades[i] = replace(f, depende_de=tuple(deps))
    unidades.sort(key=lambda f: _natural(f.id))
    return unidades


def _instrucao(ficha: Ficha, comum: Path) -> str:
    doc = "spec" if ficha.arquivo.name.startswith("SPEC-") else "ficha"
    extra = f" Ela absorve {', '.join(ficha.absorve)}: entregue tudo numa só branch."
    extra = extra if ficha.absorve else ""
    return (
        f"Execute a unidade descrita na {doc} {ficha.arquivo}.{extra} Antes, leia as regras de "
        f"execução em {comum}. A {doc} e as regras são parte do plano e ficam no worktree "
        "fixo da branch de integração: leia-as por esse caminho absoluto, mesmo que o seu "
        "worktree seja mais antigo e não as tenha."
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
    """Cadastra/atualiza no banco as fases das fichas (a fila). Estado de fase não é tocado."""
    cfg = config or Config()
    if not fichas:
        raise core.ErroPonte(f"nenhuma ficha {cfg.fichas_glob} com front matter no diretório")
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
        f"sync: {len(dados)} fases | novas {len(novas)} {novas or ''} | "
        f"atualizadas {len(mudadas)} {mudadas or ''} | "
        f"inalteradas {len(dados) - len(novas) - len(mudadas)}"
    )
    return {"fases": resumo["fases"], "novas": novas, "atualizadas": mudadas}


def podar(con: sqlite3.Connection, fichas: list[Ficha], agora: float | None = None) -> list[str]:
    """Apaga as fases do banco que saíram do plano (absorvidas, descartadas), nos planos que as
    fichas cobrem. Nunca apaga fase mesclada, com review ou em andamento: essas ficam e são
    ficam no banco."""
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
    """O caminho a partir de `docs/`, para a tabela não carregar o caminho da máquina."""
    partes = arquivo.parts
    return Path(*partes[partes.index("docs") :]) if "docs" in partes else Path(arquivo.name)


def _estado(con: sqlite3.Connection, ficha: Ficha, agora: float) -> str:
    existe = con.execute("SELECT 1 FROM phases WHERE id=?", (ficha.id,)).fetchone()
    if existe is None:
        return "? não sincronizada"
    st = core.status_da_fase(con, ficha.id, agora)
    if st != "OPEN":
        return _SELO[st]
    pendentes = core.bloqueios(con, ficha.id, agora)
    if pendentes:
        return "🔒 aguarda " + ", ".join(_curto(p) for p in pendentes)
    return "⏳ na fila"


def tabela(con: sqlite3.Connection, fichas: list[Ficha], agora: float | None = None) -> str:
    """A tabela de estado, para ficar entre os marcadores do plano."""
    t = time.time() if agora is None else agora
    linhas = ["| Estado | UT | Título | Raia | Depende de | Ficha |", "|---|---|---|---|---|---|"]
    for f in fichas:
        deps = ", ".join(_curto(d) for d in f.depende_de) or "-"
        rel = _relativo(f.arquivo)
        fase = f.fase + "".join(f" (+{_curto(a)})" for a in f.absorve)
        linhas.append(
            f"| {_estado(con, f, t)} | {fase} | {f.titulo} | {f.raia or '-'} | {deps} | `{rel}` |"
        )
    mescladas = sum(1 for f in fichas if _estado(con, f, t) == _SELO["MERGED"])
    linhas.append("")
    linhas.append(f"_{mescladas} de {len(fichas)} unidades mescladas._")
    return "\n".join(linhas)


def gravar_tabela(plano_md: Path, conteudo: str) -> bool:
    """Troca o que está entre os marcadores do plano. Devolve True se o arquivo mudou."""
    texto = plano_md.read_text(encoding="utf-8")
    i, j = texto.find(MARCA_INICIO), texto.find(MARCA_FIM)
    if i < 0 or j < 0 or j < i:
        raise core.ErroPonte(
            f"{plano_md.name}: faltam os marcadores {MARCA_INICIO} e {MARCA_FIM} da fila"
        )
    novo = texto[: i + len(MARCA_INICIO)] + "\n" + conteudo + "\n" + texto[j:]
    if novo == texto:
        return False
    plano_md.write_text(novo, encoding="utf-8")
    return True


_ESTADO_SPEC = re.compile(r"^\|\s*\*\*Estado\*\*\s*\|\s*([^|]+?)\s*\|", re.MULTILINE)


def indice(
    con: sqlite3.Connection, raiz: Path, agora: float | None = None, *, config: Config | None = None
) -> str:
    """O índice de todas as specs de `raiz/<área>/SPEC-*.md`: área, estado da spec e da fase."""
    t = time.time() if agora is None else agora
    linhas = [
        "| Área | Spec | Título | Estado da spec | Fase no ponte | Absorve |",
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
