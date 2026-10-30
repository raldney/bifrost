"""Glob de caminho com semântica de segmentos (diferente de `fnmatch`, que deixa `*` cruzar `/`).

`*` e `?` nunca cruzam `/`; `**` como segmento inteiro cruza diretórios (`dir/**` casa tudo sob
`dir/`, `**/x.py` casa `x.py` em qualquer profundidade). Sem classes `[...]` nem outras mágicas.
"""

import re
from functools import lru_cache


@lru_cache(maxsize=512)
def _compilar(padrao: str) -> re.Pattern[str]:
    partes = padrao.split("/")
    regex = ""
    for i, parte in enumerate(partes):
        ultima = i == len(partes) - 1
        if parte == "**":
            regex += ".*" if ultima else "(?:[^/]+/)*"
            continue
        regex += "".join(
            "[^/]*" if c == "*" else "[^/]" if c == "?" else re.escape(c) for c in parte
        )
        if not ultima:
            regex += "/"
    return re.compile(regex)


def casa(caminho: str, padrao: str) -> bool:
    """True se `caminho` (relativo, com `/`) casa com `padrao`."""
    return _compilar(padrao).fullmatch(caminho) is not None
