"""Path glob with segment semantics (unlike `fnmatch`, which lets `*` cross `/`).

`*` and `?` never cross `/`; `**` as a whole segment crosses directories (`dir/**` matches
everything under `dir/`, `**/x.py` matches `x.py` at any depth). No `[...]` classes or other magic.
"""

import re
from functools import lru_cache


@lru_cache(maxsize=512)
def _compile(pattern: str) -> re.Pattern[str]:
    parts = pattern.split("/")
    regex = ""
    for i, part in enumerate(parts):
        last = i == len(parts) - 1
        if part == "**":
            regex += ".*" if last else "(?:[^/]+/)*"
            continue
        regex += "".join(
            "[^/]*" if c == "*" else "[^/]" if c == "?" else re.escape(c) for c in part
        )
        if not last:
            regex += "/"
    return re.compile(regex)


def matches(path: str, pattern: str) -> bool:
    """True if `path` (relative, with `/`) matches `pattern`."""
    return _compile(pattern).fullmatch(path) is not None
