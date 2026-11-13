"""Checks the plan's fichas and specs. Knows no project: what is specific to each repo lives in
`.bifrost/config.toml`, section `[specs]`.

Generic rules (always): fields and types of the front matter, repeated `id`, `depends_on` and
`absorbs` citing an id that does not exist, dependency cycle, a unit that absorbs itself or that
absorbs each other with another unit, and a warning for overlapping `touches` between units of the
same lane with no dependency between them. The old spellings (`depende_de`, `absorve`, `toca`...)
are read as aliases; messages quote the spelling the author wrote.

Project rules (without the section, they do not run):

    [[specs.proibir_padroes]]
    padrao = "TODO"                 # regex that must not appear in the text of any unit
    motivo = "close before merging"

    [specs]
    exigir_caminhos_existentes = '`(src/[\\w./-]+)`'   # regex with one group: the cited path

The cited path must exist at the repository root or match a glob of the unit's `touches`.
"""

import fnmatch
import re
from collections.abc import Collection, Sequence
from dataclasses import asdict, dataclass, field
from itertools import combinations
from pathlib import Path
from typing import Any, TypeGuard, cast

from bifrost import config as configuracao
from bifrost import frontmatter, plano
from bifrost.erros import ErroBifrost

CONFIG = Path(".bifrost") / "config.toml"
_LISTAS = ("depends_on", "absorbs", "touches")
_DESCRICAO = {"priority": "integer", "critica": "true or false"}
_DESCRICAO.update({campo: "list of strings" for campo in _LISTAS})


@dataclass(frozen=True, slots=True)
class Problema:
    nivel: str  # "erro" ou "aviso"
    arquivo: str
    campo: str
    mensagem: str


@dataclass(frozen=True, slots=True)
class Relatorio:
    unidades: int
    problemas: tuple[Problema, ...]

    @property
    def erros(self) -> int:
        return sum(p.nivel == "erro" for p in self.problemas)

    @property
    def avisos(self) -> int:
        return sum(p.nivel == "aviso" for p in self.problemas)

    def codigo(self) -> int:
        return 1 if self.erros else 0


@dataclass(frozen=True, slots=True)
class _Unidade:
    arquivo: Path
    texto: str
    meta: dict[str, Any]  # canonical keys (see `frontmatter.normalizar`)
    escrito: dict[str, str] = field(default_factory=dict[str, str])  # canonical -> alias written

    @property
    def id(self) -> str:
        return str(self.meta.get("id"))

    def nome(self, campo: str) -> str:
        """The spelling of the field as the author wrote it (for messages)."""
        return self.escrito.get(campo, campo)


@dataclass(frozen=True, slots=True)
class _Regras:
    proibidos: tuple[tuple[re.Pattern[str], str, str], ...]
    caminho: re.Pattern[str] | None


def _compilar(padrao: str, chave: str) -> re.Pattern[str]:
    try:
        return re.compile(padrao)
    except re.error as e:
        raise ErroBifrost(
            f"{CONFIG}: {chave} has an invalid regex '{padrao}' ({e})", codigo="CONFIG_INVALID"
        ) from e


def _regras(cfg: dict[str, Any]) -> _Regras:
    proibidos: list[tuple[re.Pattern[str], str, str]] = []
    for item in cast("list[object]", cfg.get("proibir_padroes", [])):
        d = cast("dict[str, object]", item) if isinstance(item, dict) else {}
        padrao, motivo = d.get("padrao"), d.get("motivo")
        if not (isinstance(padrao, str) and isinstance(motivo, str)):
            raise ErroBifrost(
                f"{CONFIG}: [[specs.proibir_padroes]] needs padrao and motivo",
                codigo="CONFIG_INVALID",
            )
        proibidos.append((_compilar(padrao, "proibir_padroes"), padrao, motivo))
    caminho = None
    if "exigir_caminhos_existentes" in cfg:
        caminho = _compilar(cfg["exigir_caminhos_existentes"], "exigir_caminhos_existentes")
        if caminho.groups != 1:
            raise ErroBifrost(
                f"{CONFIG}: exigir_caminhos_existentes needs exactly one capture group",
                codigo="CONFIG_INVALID",
            )
    return _Regras(tuple(proibidos), caminho)


def _achado(nivel: str, arquivo: Path, campo: str, msg: str) -> Problema:
    return Problema(nivel, arquivo.name, campo, f"{arquivo.name}: {msg}")


def lista_de_textos(valor: object) -> TypeGuard[list[str]]:
    return isinstance(valor, list) and all(isinstance(x, str) for x in cast("list[object]", valor))


def _tipo_ok(campo: str, valor: object) -> bool:
    if campo == "priority":
        return isinstance(valor, int) and not isinstance(valor, bool)
    if campo == "critica":
        return isinstance(valor, bool)
    if campo in _LISTAS:
        return lista_de_textos(valor)
    return isinstance(valor, str)


def _lista(meta: dict[str, Any], campo: str) -> tuple[str, ...]:
    valor = meta.get(campo, [])
    return tuple(valor) if lista_de_textos(valor) else ()


def _tipos(u: _Unidade) -> list[Problema]:
    m = u.meta
    achados = [
        _achado("erro", u.arquivo, c, f"required field missing: {c}")
        for c in sorted(plano.OBRIGATORIOS - set(m))
    ]
    achados += [
        _achado("erro", u.arquivo, c, f"unknown field: {c}") for c in sorted(set(m) - plano.CAMPOS)
    ]
    for campo, valor in m.items():
        if campo in plano.CAMPOS and not _tipo_ok(campo, valor):
            esperado = _DESCRICAO.get(campo, "text")
            nome = u.nome(campo)
            achados.append(_achado(
                "erro", u.arquivo, nome, f"field {nome} must be {esperado}, got {valor!r}"
            ))  # fmt: skip
    return achados


def _mapear(unidades: list[_Unidade]) -> tuple[dict[str, _Unidade], list[Problema]]:
    """One id per unit. Fichas come before specs: a spec with the same id replaces the ficha
    (as in `plan sync`); repeating an id within the same kind is an error."""
    por_id: dict[str, _Unidade] = {}
    visto: dict[tuple[bool, str], Path] = {}
    achados: list[Problema] = []
    for u in unidades:
        if not isinstance(u.meta.get("id"), str):
            continue
        chave = (u.arquivo.name.startswith("SPEC-"), u.id)
        if chave in visto:
            achados.append(_achado(
                "erro", u.arquivo, "id", f"repeated id {u.id} (also in {visto[chave].name})"
            ))  # fmt: skip
            continue
        visto[chave] = u.arquivo
        por_id[u.id] = u
    return por_id, achados


def _referencias(por_id: dict[str, _Unidade]) -> list[Problema]:
    achados: list[Problema] = []
    for u in por_id.values():
        for campo in ("depends_on", "absorbs"):
            nome = u.nome(campo)
            for alvo in _lista(u.meta, campo):
                if alvo not in por_id:
                    achados.append(_achado(
                        "erro", u.arquivo, nome,
                        f"field {nome} cites '{alvo}', which does not exist",
                    ))  # fmt: skip
        if u.id in _lista(u.meta, "absorbs"):
            nome = u.nome("absorbs")
            achados.append(_achado(
                "erro", u.arquivo, nome, f"field {nome} cites the unit itself"
            ))  # fmt: skip
    return achados


def _absorcoes_mutuas(por_id: dict[str, _Unidade]) -> list[Problema]:
    achados: list[Problema] = []
    pares: set[tuple[str, str]] = set()
    for u in por_id.values():
        for a in _lista(u.meta, "absorbs"):
            if a == u.id or a not in por_id or u.id not in _lista(por_id[a].meta, "absorbs"):
                continue
            par = (min(u.id, a), max(u.id, a))
            if par not in pares:
                pares.add(par)
                nome = u.nome("absorbs")
                achados.append(_achado(
                    "erro", u.arquivo, nome,
                    f"field {nome}: {par[0]} and {par[1]} absorb each other",
                ))  # fmt: skip
    return achados


def ciclos(grafo: dict[str, list[str]]) -> list[list[str]]:
    achados: list[list[str]] = []
    estado: dict[str, int] = {}  # 1: on the current path; 2: already visited
    caminho: list[str] = []

    def visita(no: str) -> None:
        estado[no] = 1
        caminho.append(no)
        for vizinho in grafo[no]:
            if estado.get(vizinho) == 1:
                achados.append([*caminho[caminho.index(vizinho) :], vizinho])
            elif vizinho not in estado:
                visita(vizinho)
        caminho.pop()
        estado[no] = 2

    for no in grafo:
        if no not in estado:
            visita(no)
    return achados


def _alcance(grafo: dict[str, list[str]], inicio: str) -> set[str]:
    visto: set[str] = set()
    pilha = list(grafo[inicio])
    while pilha:
        no = pilha.pop()
        if no not in visto:
            visto.add(no)
            pilha.extend(grafo[no])
    return visto


def _casa(p: str, q: str) -> bool:
    return p == q or fnmatch.fnmatchcase(p, q) or fnmatch.fnmatchcase(q, p)


def _conflitos(por_id: dict[str, _Unidade], mescladas: Collection[str] = ()) -> list[Problema]:
    """Cycles and overlapping `toca`, only among the units that go to the queue (without the
    absorbed ones). A unit already merged does not compete for files: a pair that includes it
    raises no warning."""
    dona = {
        a: u.id for u in por_id.values() for a in _lista(u.meta, "absorbs")
        if a in por_id and a != u.id
    }  # fmt: skip
    fila = {i: u for i, u in por_id.items() if i not in dona}
    grafo = {
        i: sorted({n for d in _lista(u.meta, "depends_on")
                   if (n := dona.get(d, d)) in fila and n != i})
        for i, u in fila.items()
    }  # fmt: skip
    achados: list[Problema] = []
    for ciclo in ciclos(grafo):
        arquivo = fila[ciclo[0]].arquivo
        nome = fila[ciclo[0]].nome("depends_on")
        achados.append(_achado(
            "erro", arquivo, nome, f"field {nome} forms a cycle: {' -> '.join(ciclo)}"
        ))  # fmt: skip
    for x, y in combinations(fila, 2):
        if x in mescladas or y in mescladas:
            continue
        ux, uy = fila[x], fila[y]
        raia = ux.meta.get("lane")
        if raia is None or raia != uy.meta.get("lane"):
            continue
        if y in _alcance(grafo, x) or x in _alcance(grafo, y):
            continue
        pares = sorted({
            (p, q)
            for p in _lista(ux.meta, "touches")
            for q in _lista(uy.meta, "touches")
            if _casa(p, q)
        })  # fmt: skip
        if pares:
            comuns = ", ".join(p if p == q else f"{p} ~ {q}" for p, q in pares)
            nome = ux.nome("touches")
            achados.append(_achado(
                "aviso", ux.arquivo, nome,
                f"field {nome} of {x} conflicts with {y} (lane {raia}, no dependency between them):"
                f" {comuns}",
            ))  # fmt: skip
    return achados


def _textos(u: _Unidade, repo: Path, regras: _Regras) -> list[Problema]:
    achados: list[Problema] = []
    for rx, padrao, motivo in regras.proibidos:
        if m := rx.search(u.texto):
            achados.append(_achado(
                "erro", u.arquivo, "texto",
                f"matches the pattern '{padrao}' ({motivo}): '{m.group()}'",
            ))  # fmt: skip
    if regras.caminho is not None:
        citados = dict.fromkeys(m.group(1) for m in regras.caminho.finditer(u.texto))
        for p in citados:
            toca = _lista(u.meta, "touches")
            if (repo / p).exists() or any(fnmatch.fnmatchcase(p, t) for t in toca):
                continue
            achados.append(_achado(
                "erro", u.arquivo, "texto",
                f"cites the path '{p}', which does not exist at the repo root nor match the "
                f"{u.nome('touches')}",
            ))  # fmt: skip
    return achados


def verificar(
    repo: Path,
    pasta: Path,
    pastas_specs: Sequence[Path] | None = None,
    mescladas: Collection[str] = (),
) -> Relatorio:
    """Checks the `ut-*.md` files in `pasta` and the `SPEC-*.md` files in `pastas_specs`
    (default: the spec folders next to the plan, as in `plan sync`). `mescladas`: ids already
    merged, left out of the overlapping-`touches` warning."""
    config = configuracao.carregar(repo)
    regras = _regras(config.specs)
    pastas = plano.descobrir_specs(pasta, config) if pastas_specs is None else list(pastas_specs)
    arquivos = sorted(pasta.glob(config.fichas_glob))
    arquivos += [a for p in pastas for a in sorted(p.glob(config.specs_glob))]
    achados: list[Problema] = []
    unidades: list[_Unidade] = []
    total = 0
    for arq in arquivos:
        texto = arq.read_text(encoding="utf-8")
        meta, erro, _ = frontmatter.separar(texto)
        if erro is not None:
            total += 1
            achados.append(_achado("erro", arq, "front matter", erro))
        elif meta is not None:
            total += 1
            norm = frontmatter.normalizar(meta)
            achados += [
                _achado("erro", arq, antigo, f"duplicate field: {novo} and {antigo}")
                for novo, antigo in norm.duplicados
            ]
            unidades.append(_Unidade(arq, texto, norm.meta, norm.escrito))
    for u in unidades:
        achados += _tipos(u)
    por_id, duplicados = _mapear(unidades)
    achados += duplicados
    achados += _referencias(por_id)
    achados += _absorcoes_mutuas(por_id)
    achados += _conflitos(por_id, mescladas)
    for u in unidades:
        achados += _textos(u, repo, regras)
    return Relatorio(total, tuple(achados))


def para_json(rel: Relatorio) -> dict[str, Any]:
    return {
        "specs": rel.unidades,
        "erros": rel.erros,
        "avisos": rel.avisos,
        "problemas": [asdict(p) for p in rel.problemas],
    }
