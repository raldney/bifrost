"""Path glob with segment semantics (unlike `fnmatch`, which lets `*` cross `/`).

`*` and `?` never cross `/`; `**` as a whole segment crosses directories (`dir/**` matches
everything under `dir/`, `**/x.py` matches `x.py` at any depth). No `[...]` classes or other magic.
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
    """True if `caminho` (relative, with `/`) matches `padrao`."""
    return _compilar(padrao).fullmatch(caminho) is not None
