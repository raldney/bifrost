"""Readable bifrost log: one line with a timestamp, on stderr (stdout is left for JSON/tables).

`BIFROST_LOG_ARQUIVO` also writes to a file (the MCP server uses this: its stdout is the protocol
and the client session hides stderr). `BIFROST_SILENCIO=1` turns it off (used in tests)."""

import os
import sys
import time
from pathlib import Path


def registrar(msg: str, *, quem: str = "bifrost") -> None:
    if os.environ.get("BIFROST_SILENCIO") == "1":
        return
    linha = f"[{time.strftime('%H:%M:%S')}] {quem}: {msg}"
    print(linha, file=sys.stderr, flush=True)  # noqa: T201
    if arquivo := os.environ.get("BIFROST_LOG_ARQUIVO"):
        try:
            Path(arquivo).parent.mkdir(parents=True, exist_ok=True)
            with open(arquivo, "a", encoding="utf-8") as f:
                f.write(linha + "\n")
        except OSError:
            pass
