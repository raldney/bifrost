"""Front matter of the plan documents: TOML between `+++` lines.

Canonical keys are in English; the old (Portuguese) spellings are still read as aliases. This is
the single place where the two spellings meet: everything else reads the normalized dictionary.
"""

import tomllib
from dataclasses import dataclass
from typing import Any

# alias -> canonical name
ALIASES = {
    "titulo": "title",
    "depende_de": "depends_on",
    "absorve": "absorbs",
    "toca": "touches",
    "raia": "lane",
    "prioridade": "priority",
    "dono": "owner",
    "critica": "critical",
    "plano": "plan_file",
    "implementer": "implementers",
    "implementador": "implementers",
    "implementadores": "implementers",
    "assignee": "implementers",
    "assignees": "implementers",
    "reviewer": "reviewers",
    "revisor": "reviewers",
    "revisores": "reviewers",
    "validator": "reviewers",
    "validators": "reviewers",
    "validador": "reviewers",
    "validadores": "reviewers",
}


@dataclass(frozen=True, slots=True)
class Normalized:
    meta: dict[str, Any]  # canonical keys only (aliases renamed)
    written: dict[str, str]  # canonical -> the alias the author wrote (only when an alias was used)
    warnings: tuple[tuple[str, str], ...]  # deprecations: (alias, canonical)
    duplicates: tuple[tuple[str, str], ...]  # (canonical, alias) written together; canonical wins


def normalize(meta: dict[str, Any]) -> Normalized:
    """Pure: renames the aliases to the canonical keys. A field written in both spellings keeps
    the canonical value and is reported in `duplicates`."""
    output: dict[str, Any] = {k: v for k, v in meta.items() if k not in ALIASES}
    written: dict[str, str] = {}
    warnings: list[tuple[str, str]] = []
    duplicates: list[tuple[str, str]] = []
    for old, new in ALIASES.items():
        if old not in meta:
            continue
        if new in meta:
            duplicates.append((new, old))
            continue
        output[new] = meta[old]
        written[new] = old
        warnings.append((old, new))
    return Normalized(output, written, tuple(warnings), tuple(duplicates))


def split_front_matter(text: str) -> tuple[dict[str, Any] | None, str | None, str]:
    """(meta, error, body). Without front matter: (None, None, text), the file is not tracked."""
    if not text.startswith("+++\n"):
        return None, None, text
    end = text.find("\n+++\n", 4)
    if end < 0:
        return None, "no closing '+++' line", text
    body = text[end + 5 :]
    try:
        return tomllib.loads(text[4:end]), None, body
    except tomllib.TOMLDecodeError as e:
        return None, f"invalid TOML ({e})", body
