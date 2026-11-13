"""`bifrost docs check`: validates plans, units, specs, decisions and runbooks by `kind`.

Read-only. It knows no project: where each kind lives comes from `[docs]` in `.bifrost/config.toml`.
The lifecycle `status` is declared by the owner; progress (how many units are merged) is never
typed, it comes from bifrost's state and git. An ERROR is a document bifrost cannot trust; a
WARNING is something that ages or drifts (`--strict` makes warnings fail too).
"""

import fnmatch
import re
from collections import Counter
from collections.abc import Collection, Sequence
from dataclasses import asdict, dataclass, field
from datetime import date
from pathlib import Path
from typing import Any
from urllib.parse import unquote

from bifrost import config as configuracao
from bifrost import frontmatter, plano
from bifrost.erros import ErroBifrost
from bifrost.specs import ciclos, lista_de_textos

KINDS = ("plan", "unit", "spec", "decision", "runbook", "session")
_CICLO_DE_VIDA = ("draft", "active", "done", "abandoned", "archived")
STATUS: dict[str, tuple[str, ...]] = {
    "plan": _CICLO_DE_VIDA,
    "unit": _CICLO_DE_VIDA,
    "spec": _CICLO_DE_VIDA,
    "decision": ("proposed", "accepted", "superseded", "rejected"),
    "runbook": (),
    "session": (),
}
_ABERTOS = ("draft", "active")
_TEXTOS = ("id", "title", "kind", "status", "owner", "area", "lane", "plan", "branch", "plano")
_LISTAS = ("depends_on", "absorbs", "touches")
_DATAS = ("created_at", "updated_at")
_ISO = re.compile(r"\d{4}-\d{2}-\d{2}")
_AREA = re.compile(r"[a-z0-9]+(-[a-z0-9]+)*")
_SHA = re.compile(r"`[0-9a-f]{7,40}`")
_LINHA = re.compile(r"[\w./-]*\.(?:py|tsx?|java|md|toml|json|xml)(?:`)?:\d+")
_LINK = re.compile(r"\[[^\]]*\]\(([^)\s]+)(?:\s+\"[^\"]*\")?\)")
_CERCA = re.compile(r"^(```|~~~).*?^\1[^\n]*$", re.MULTILINE | re.DOTALL)
_ESQUEMA = re.compile(r"[a-zA-Z][a-zA-Z0-9+.-]*:")
_ORDEM_DE_INFERENCIA = ("unit", "spec", "decision", "runbook", "plan")  # plans last: widest glob


@dataclass(frozen=True, slots=True)
class Achado:
    nivel: str  # "erro" or "aviso"
    caminho: str
    campo: str
    regra: str
    mensagem: str


@dataclass(frozen=True, slots=True)
class Relatorio:
    documentos: dict[str, int]
    achados: tuple[Achado, ...]

    @property
    def erros(self) -> int:
        return sum(a.nivel == "erro" for a in self.achados)

    @property
    def avisos(self) -> int:
        return sum(a.nivel == "aviso" for a in self.achados)

    def codigo(self, *, estrito: bool = False) -> int:
        return 1 if self.erros or (estrito and self.avisos) else 0


@dataclass(slots=True)
class _Doc:
    arquivo: Path
    rel: str
    corpo: str
    meta: dict[str, Any] | None
    escrito: dict[str, str] = field(default_factory=dict[str, str])
    inferido: str | None = None
    kind: str | None = None  # effective: declared when valid, else inferred

    def nome(self, campo: str) -> str:
        """The spelling of the field as the author wrote it."""
        return self.escrito.get(campo, campo)

    @property
    def id(self) -> str | None:
        valor = (self.meta or {}).get("id")
        return valor if isinstance(valor, str) and valor else None


class _Achados:
    def __init__(self) -> None:
        self.itens: list[Achado] = []

    def erro(self, d: _Doc, campo: str, regra: str, msg: str) -> None:
        self.itens.append(Achado("erro", d.rel, campo, regra, msg))

    def aviso(self, d: _Doc, campo: str, regra: str, msg: str) -> None:
        self.itens.append(Achado("aviso", d.rel, campo, regra, msg))


def _relativo(repo: Path, arquivo: Path) -> str:
    try:
        return arquivo.resolve().relative_to(repo).as_posix()
    except ValueError:
        return str(arquivo)


def _globs_por_kind(cfg: configuracao.DocsCfg) -> dict[str, tuple[str, ...]]:
    return {
        "unit": cfg.units_glob, "spec": cfg.specs_glob, "decision": cfg.decisions_glob,
        "runbook": cfg.runbooks_glob, "plan": cfg.plans_glob,
    }  # fmt: skip


def _inferir(rel: str, cfg: configuracao.Config) -> str | None:
    nome = Path(rel).name
    if fnmatch.fnmatchcase(nome, cfg.fichas_glob):
        return "unit"
    if fnmatch.fnmatchcase(nome, cfg.specs_glob):
        return "spec"
    globs = _globs_por_kind(cfg.docs)
    for kind in _ORDEM_DE_INFERENCIA:
        if any(fnmatch.fnmatchcase(rel, g) for g in globs[kind]):
            return kind
    return None


def _descobrir(repo: Path, cfg: configuracao.Config) -> dict[Path, str]:
    achados: dict[Path, str] = {}
    globs = _globs_por_kind(cfg.docs)
    for kind in _ORDEM_DE_INFERENCIA:
        for g in globs[kind]:
            for arq in sorted(repo.glob(g)):
                if arq.is_file():
                    achados.setdefault(arq.resolve(), kind)
    return achados


def _expandir(caminhos: Sequence[Path]) -> list[Path]:
    saida: list[Path] = []
    for c in caminhos:
        if not c.exists():
            raise ErroBifrost(f"path {c} does not exist")
        saida += sorted(c.rglob("*.md")) if c.is_dir() else [c]
    return [p.resolve() for p in saida]


def _ler(
    arquivo: Path, repo: Path, cfg: configuracao.Config, kinds: dict[Path, str]
) -> tuple[_Doc, str | None]:
    """The document and the front matter error, if any."""
    rel = _relativo(repo, arquivo)
    inferido = kinds.get(arquivo) or _inferir(rel, cfg)
    try:
        texto = arquivo.read_text(encoding="utf-8")
    except UnicodeDecodeError:
        return _Doc(arquivo, rel, "", None, inferido=inferido, kind=inferido), "not valid UTF-8"
    meta, erro, corpo = frontmatter.separar(texto)
    return _Doc(arquivo, rel, corpo, meta, inferido=inferido, kind=inferido), erro


def _front_matter(d: _Doc, erro: str | None, achados: _Achados) -> None:
    if erro is not None:
        achados.erro(d, "front matter", "front-matter", erro)
    elif d.meta is None:
        achados.aviso(d, "front matter", "front-matter", "no front matter (document not tracked)")


def _lista(d: _Doc, campo: str) -> list[str]:
    valor = (d.meta or {}).get(campo)
    return valor if lista_de_textos(valor) else []


def _tipo_ok(campo: str, valor: object) -> bool:
    if campo == "priority":
        return isinstance(valor, int) and not isinstance(valor, bool)
    if campo == "critica":
        return isinstance(valor, bool)
    if campo in _LISTAS:
        return lista_de_textos(valor)
    return isinstance(valor, str)


_ESPERADO = {
    "priority": "integer",
    "critica": "true or false",
    **dict.fromkeys(_LISTAS, "a list of strings"),
}


def _tipos(d: _Doc, meta: dict[str, Any], achados: _Achados) -> None:
    for campo, valor in meta.items():
        if campo in (*_TEXTOS, *_LISTAS, "priority", "critica") and not _tipo_ok(campo, valor):
            nome = d.nome(campo)
            esperado = _ESPERADO.get(campo, "text")
            achados.erro(d, nome, "type", f"field {nome} must be {esperado}, got {valor!r}")


def _datas(d: _Doc, meta: dict[str, Any], achados: _Achados) -> None:
    for campo in _DATAS:
        if campo not in meta:
            continue
        valor = meta[campo]
        if type(valor) is date or (isinstance(valor, str) and _data_valida(valor)):
            continue
        achados.erro(d, campo, "date", f"field {campo} must be a date YYYY-MM-DD, got {valor!r}")


def _data_valida(texto: str) -> bool:
    if not _ISO.fullmatch(texto):
        return False
    try:
        date.fromisoformat(texto)
    except ValueError:
        return False
    return True


def _desconhecidos(d: _Doc, meta: dict[str, Any], achados: _Achados) -> None:
    for campo in sorted(set(meta) - plano.CAMPOS):
        emite = achados.erro if d.kind in ("unit", "spec") else achados.aviso
        emite(d, campo, "unknown-field", f"unknown field: {campo}")


def _kind(d: _Doc, meta: dict[str, Any], estrito: bool, achados: _Achados) -> None:
    declarado = meta.get("kind")
    if declarado is None:
        if estrito:
            como = f"inferred: {d.inferido}" if d.inferido else "could not infer it"
            achados.aviso(d, "kind", "kind", f"kind is missing ({como})")
        return
    if isinstance(declarado, str) and declarado in KINDS:
        d.kind = declarado
    elif isinstance(declarado, str):
        achados.erro(d, "kind", "kind", f"kind '{declarado}' is not one of: {', '.join(KINDS)}")


def _status(d: _Doc, meta: dict[str, Any], achados: _Achados) -> None:
    status = meta.get("status")
    if status is None:
        if d.kind in ("plan", "unit", "spec"):
            achados.aviso(d, "status", "status", f"status is missing (kind {d.kind})")
        return
    if not isinstance(status, str) or d.kind is None:
        return
    validos = STATUS[d.kind]
    if not validos:
        achados.erro(d, "status", "status", f"kind {d.kind} has no status, got '{status}'")
    elif status not in validos:
        achados.erro(
            d, "status", "status", f"status '{status}' is not one of: {', '.join(validos)}"
        )


def _obrigatorios(d: _Doc, meta: dict[str, Any], achados: _Achados) -> None:
    if d.kind in ("unit", "spec") and "title" not in meta:
        achados.erro(d, "title", "missing-field", "required field missing: title")
    if d.kind == "plan":
        for campo in ("owner", "updated_at"):
            if campo not in meta:
                achados.aviso(d, campo, "missing-field", f"{campo} is missing (kind plan)")


def _area(d: _Doc, meta: dict[str, Any], achados: _Achados) -> None:
    area = meta.get("area")
    if isinstance(area, str) and not _AREA.fullmatch(area):
        achados.aviso(d, "area", "area", f"area '{area}' should be lowercase words joined by '-'")


def _campos(d: _Doc, estrito: bool, achados: _Achados) -> None:
    """Rules that read only the document's own front matter."""
    if d.meta is None:
        return
    norm = frontmatter.normalizar(d.meta)
    d.escrito = norm.escrito
    for novo, antigo in norm.duplicados:
        achados.erro(d, antigo, "duplicate-field", f"duplicate field: {novo} and {antigo}")
    for antigo, novo in norm.avisos:
        achados.aviso(d, antigo, "deprecated-alias", f'"{antigo}" is deprecated, use "{novo}"')
    d.meta = norm.meta
    _kind(d, d.meta, estrito, achados)
    if "id" not in d.meta:
        achados.erro(d, "id", "id", "required field missing: id")
    _tipos(d, d.meta, achados)
    _datas(d, d.meta, achados)
    _desconhecidos(d, d.meta, achados)
    _status(d, d.meta, achados)
    _obrigatorios(d, d.meta, achados)
    _area(d, d.meta, achados)


def _ids(docs: list[_Doc], achados: _Achados) -> dict[str, _Doc]:
    """One id per document; a spec with the id of a unit replaces it, with a warning."""
    vistos: dict[str, list[_Doc]] = {}
    por_id: dict[str, _Doc] = {}
    for d in docs:
        if d.id is None:
            continue
        antes = vistos.setdefault(d.id, [])
        if not antes:
            por_id[d.id] = d
        elif len(antes) == 1 and {antes[0].kind, d.kind} == {"unit", "spec"}:
            spec_, unit_ = (d, antes[0]) if d.kind == "spec" else (antes[0], d)
            por_id[d.id] = spec_
            achados.aviso(
                spec_, "id", "unit-and-spec",
                f"id {d.id} is also a unit in {unit_.rel}: a ficha or a spec, never both",
            )  # fmt: skip
        else:
            achados.erro(d, "id", "id", f"repeated id {d.id} (also in {antes[0].rel})")
        antes.append(d)
    return por_id


def _referencias(docs: list[_Doc], por_id: dict[str, _Doc], achados: _Achados) -> None:
    """A document shadowed by a spec with the same id is dead (as in `plan sync`): skipped."""
    for d in docs:
        if d.id is not None and por_id[d.id] is not d:
            continue
        for campo in ("depends_on", "absorbs"):
            for alvo in _lista(d, campo):
                if alvo not in por_id:
                    nome = d.nome(campo)
                    achados.erro(
                        d, nome, "reference", f"field {nome} cites '{alvo}', which does not exist"
                    )
        pai = (d.meta or {}).get("plan")
        if not isinstance(pai, str):
            continue
        if pai not in por_id:
            achados.erro(d, "plan", "reference", f"field plan cites '{pai}', which does not exist")
        elif por_id[pai].kind != "plan":
            achados.erro(d, "plan", "reference", f"field plan cites '{pai}', which is not a plan")


def _ciclos(por_id: dict[str, _Doc], achados: _Achados) -> None:
    grafo = {
        i: sorted({a for a in _lista(d, "depends_on") if a in por_id}) for i, d in por_id.items()
    }
    for ciclo in ciclos(grafo):
        d = por_id[ciclo[0]]
        nome = d.nome("depends_on")
        achados.erro(d, nome, "cycle", f"field {nome} forms a cycle: {' -> '.join(ciclo)}")


def _mescladas(docs: list[_Doc], mescladas: Collection[str], achados: _Achados) -> None:
    for d in docs:
        status = (d.meta or {}).get("status")
        if d.id in mescladas and isinstance(status, str) and status in _ABERTOS:
            achados.aviso(
                d, "status", "merged",
                f"status is '{status}' but the phase {d.id} is already merged in bifrost",
            )  # fmt: skip


def _caminhos_citados(d: _Doc, repo: Path, raizes: Sequence[str], achados: _Achados) -> None:
    if not raizes:
        return
    cita = re.compile(
        r"`((?:" + "|".join(re.escape(r) for r in raizes) + r")/[\w./*\-{}\[\]]+\.\w+)`"
    )
    touches = _lista(d, "touches")
    for p in dict.fromkeys(cita.findall(d.corpo)):
        if any(c in p for c in "*{["):
            continue
        if (repo / p).exists() or any(fnmatch.fnmatchcase(p, t) for t in touches):
            continue
        achados.aviso(d, "texto", "path", f"cites the path '{p}', which does not exist")


def _ancoras(d: _Doc, achados: _Achados) -> None:
    for m in dict.fromkeys(x.group() for x in _SHA.finditer(d.corpo)):
        achados.aviso(d, "texto", "anchor-sha", f"commit anchor {m} (cite the symbol, not the SHA)")
    for m in dict.fromkeys(x.group() for x in _LINHA.finditer(d.corpo)):
        achados.aviso(
            d, "texto", "anchor-line", f"line anchor '{m}' (cite the symbol, not the line)"
        )


def _links(d: _Doc, achados: _Achados) -> None:
    for alvo in dict.fromkeys(_LINK.findall(_CERCA.sub("", d.corpo))):
        if alvo.startswith(("#", "/")) or _ESQUEMA.match(alvo):
            continue
        caminho = unquote(alvo.split("#", 1)[0].split("?", 1)[0])
        if caminho and not (d.arquivo.parent / caminho).exists():
            achados.aviso(d, "texto", "link", f"link '{alvo}' points to a file that does not exist")


def verificar(
    repo: Path,
    caminhos: Sequence[Path] = (),
    *,
    estrito: bool = False,
    mescladas: Collection[str] = (),
) -> Relatorio:
    """Checks the documents. Without `caminhos`, every document the `[docs]` globs find; with
    them, only those are reported (the others still count as known ids for references).
    `mescladas`: ids of the phases already merged in bifrost's state."""
    repo = repo.resolve()
    cfg = configuracao.carregar(repo)
    kinds = _descobrir(repo, cfg)
    escolhidos = _expandir(caminhos) if caminhos else sorted(kinds)
    todos = sorted({*kinds, *escolhidos})
    achados = _Achados()
    docs: list[_Doc] = []
    for arq in todos:
        d, erro = _ler(arq, repo, cfg, kinds)
        _front_matter(d, erro, achados)
        _campos(d, estrito, achados)
        _caminhos_citados(d, repo, cfg.docs.path_roots, achados)
        _ancoras(d, achados)
        _links(d, achados)
        docs.append(d)
    por_id = _ids(docs, achados)
    _referencias(docs, por_id, achados)
    _ciclos(por_id, achados)
    _mescladas(docs, mescladas, achados)
    rels = {_relativo(repo, a) for a in escolhidos}
    visiveis = tuple(
        a
        for a in sorted(achados.itens, key=lambda a: (a.caminho, a.nivel != "erro"))
        if a.caminho in rels
    )
    contagem = Counter(d.kind or "unknown" for d in docs if d.rel in rels)
    return Relatorio({k: contagem[k] for k in (*KINDS, "unknown") if contagem[k]}, visiveis)


def linhas(rel: Relatorio) -> list[str]:
    """One line per finding, then the summary."""
    saida = [
        f"{a.caminho}: {'ERRO' if a.nivel == 'erro' else 'AVISO'}: {a.campo}: {a.mensagem}"
        for a in rel.achados
    ]
    total = sum(rel.documentos.values())
    por_kind = ", ".join(f"{k} {n}" for k, n in rel.documentos.items()) or "none"
    saida.append(f"{total} documents ({por_kind}); {rel.erros} errors, {rel.avisos} warnings")
    return saida


def para_json(rel: Relatorio) -> dict[str, Any]:
    return {
        "documentos": rel.documentos,
        "erros": rel.erros,
        "avisos": rel.avisos,
        "por_regra": dict(Counter(f"{a.nivel}:{a.regra}" for a in rel.achados)),
        "achados": [asdict(a) for a in rel.achados],
    }
