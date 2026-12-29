"""Readable bifrost log: one line with a timestamp, on stderr (stdout is left for JSON/tables).

`BIFROST_LOG_FILE` also writes to a file (the MCP server uses this: its stdout is the protocol
and the client session hides stderr). `BIFROST_QUIET=1` turns it off (used in tests). The old names
`BIFROST_LOG_ARQUIVO` and `BIFROST_SILENCIO` still work."""

import contextlib
import sys
import time
from pathlib import Path

from bifrost import env


def log(msg: str, *, who: str = "bifrost") -> None:
    if env.read("BIFROST_QUIET", "BIFROST_SILENCIO") == "1":
        return
    line = f"[{time.strftime('%H:%M:%S')}] {who}: {msg}"
    # a closed terminal must not stop what is being logged, a clean-up least of all
    with contextlib.suppress(OSError, ValueError):
        print(line, file=sys.stderr, flush=True)
    if file := env.read("BIFROST_LOG_FILE", "BIFROST_LOG_ARQUIVO"):
        try:
            Path(file).parent.mkdir(parents=True, exist_ok=True)
            with open(file, "a", encoding="utf-8") as f:
                f.write(line + "\n")
        except OSError:
            pass
