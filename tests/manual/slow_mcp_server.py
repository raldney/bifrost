"""Manual probe for factory-4a: a stdio MCP server with one slow tool.

Not a test: pytest does not collect it. Register it in an MCP client, call `probe_sleep` and read
the log, which carries the server's own timestamps and the `BIFROST_*` variables it received. Only
those five variables are ever reported, so no credential reaches a transcript.

    <venv>/bin/python tests/manual/slow_mcp_server.py <log file>

Results: docs/runbooks/mcp-client-limits.md.
"""

from __future__ import annotations

import json
import os
import sys
import time
from datetime import datetime
from pathlib import Path

from mcp.server.mcpserver import MCPServer

VARIABLES = (
    "BIFROST_AGENT",
    "BIFROST_FAMILY",
    "BIFROST_ONLY_PHASE",
    "BIFROST_ROLE",
    "BIFROST_RUN_TOKEN",
)


def received() -> dict[str, str | None]:
    return {name: os.environ.get(name) for name in VARIABLES}


def record(log: Path, event: str, **fields: object) -> None:
    now = datetime.now().isoformat(timespec="milliseconds")
    line = {"at": now, "pid": os.getpid(), "event": event}
    with log.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps({**line, **fields}) + "\n")


def create_server(log: Path) -> MCPServer:
    server = MCPServer("probe")

    @server.tool()
    def probe_sleep(seconds: float) -> str:
        """Sleeps `seconds`, then returns the BIFROST_* variables the server received."""
        # A sync tool with no progress notification, like `request_review`.
        record(log, "call_received", seconds=seconds)
        started = time.monotonic()
        time.sleep(seconds)
        slept = round(time.monotonic() - started, 1)
        record(log, "call_finished", seconds=seconds, slept=slept)
        return json.dumps({"slept": slept, "env": received()})

    return server


def main() -> None:
    log = Path(sys.argv[1])
    record(log, "server_started", env=received())
    create_server(log).run()


if __name__ == "__main__":
    main()
