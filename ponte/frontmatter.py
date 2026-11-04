"""Front matter of the plan documents: TOML between `+++` lines.

Canonical keys are in English; the old (Portuguese) spellings are still read as aliases. This is
the single place where the two spellings meet: everything else reads the normalized dictionary.
"""

import tomllib
from dataclasses import dataclass
from typing import Any

# alias -> canonical name
APELIDOS = {
    "titulo": "title",
    "depende_de": "depends_on",
    "absorve": "absorbs",
    "toca": "touches",
    "raia": "lane",
    "prioridade": "priority",
    "dono": "owner",
}


@dataclass(frozen=True, slots=True)
class Normalizado:
    meta: dict[str, Any]  # canonical keys only (aliases renamed)
    escrito: dict[str, str]  # canonical -> the alias the author wrote (only when an alias was used)
    avisos: tuple[tuple[str, str], ...]  # deprecations: (alias, canonical)
    duplicados: tuple[tuple[str, str], ...]  # (canonical, alias) written together; canonical wins


def normalizar(meta: dict[str, Any]) -> Normalizado:
    """Pure: renames the aliases to the canonical keys. A field written in both spellings keeps
    the canonical value and is reported in `duplicados`."""
    saida: dict[str, Any] = {k: v for k, v in meta.items() if k not in APELIDOS}
    escrito: dict[str, str] = {}
    avisos: list[tuple[str, str]] = []
    duplicados: list[tuple[str, str]] = []
    for antigo, novo in APELIDOS.items():
        if antigo not in meta:
            continue
        if novo in meta:
            duplicados.append((novo, antigo))
            continue
        saida[novo] = meta[antigo]
        escrito[novo] = antigo
        avisos.append((antigo, novo))
    return Normalizado(saida, escrito, tuple(avisos), tuple(duplicados))


def separar(texto: str) -> tuple[dict[str, Any] | None, str | None, str]:
    """(meta, error, body). Without front matter: (None, None, text), the file is not tracked."""
    if not texto.startswith("+++\n"):
        return None, None, texto
    fim = texto.find("\n+++\n", 4)
    if fim < 0:
        return None, "no closing '+++' line", texto
    corpo = texto[fim + 5 :]
    try:
        return tomllib.loads(texto[4:fim]), None, corpo
    except tomllib.TOMLDecodeError as e:
        return None, f"invalid TOML ({e})", corpo
