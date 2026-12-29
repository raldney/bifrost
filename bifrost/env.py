"""Environment variables with an old (Portuguese) spelling kept as a fallback.

bifrost reads the English name first and the old one when the English one is not set. Where bifrost
SETS variables for a hook or a script, it sets both (`both`), so scripts written for the old
names keep working.
"""

import os

# English name -> old name
LEGACY = {
    "BIFROST_HEARTBEAT_S": "BIFROST_BATIMENTO_S",
    "BIFROST_LOG_FILE": "BIFROST_LOG_ARQUIVO",
    "BIFROST_QUIET": "BIFROST_SILENCIO",
    "BIFROST_PHASE": "BIFROST_FASE",
    "BIFROST_MERGE_CONFIRMED": "BIFROST_MERGE_CONFIRMADO",
}


# What tells a server who it is and what its run may do. The commands of a gate do not need it, and
# what they print is kept with the review for other agents to read.
_OWN = ("BIFROST_ADMIN", "BIFROST_ONLY_PHASE", "BIFROST_ROLE", "BIFROST_RUN_TOKEN")


def for_checks() -> dict[str, str]:
    """This process's environment, for a gate command or a `[merge].checks` one."""
    return {k: v for k, v in os.environ.items() if k not in _OWN}


def read(new: str, old: str, default: str | None = None) -> str | None:
    """The value of `new`, else of `old`, else `default`."""
    if new in os.environ:
        return os.environ[new]
    return os.environ.get(old, default)


def both(name: str, value: str) -> dict[str, str]:
    """`{English name: value, old name: value}` for a variable of `LEGACY`."""
    return {name: value, LEGACY[name]: value}
