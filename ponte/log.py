"""Log legível do ponte: uma linha com hora, no stderr (o stdout fica para o JSON/tabelas).

`PONTE_LOG_ARQUIVO` também grava num arquivo (o servidor MCP usa isso: o stdout dele é o protocolo
e a sessão do cliente esconde o stderr). `PONTE_SILENCIO=1` desliga (usado nos testes)."""

import os
import sys
import time
from pathlib import Path


def registrar(msg: str, *, quem: str = "ponte") -> None:
    if os.environ.get("PONTE_SILENCIO") == "1":
        return
    linha = f"[{time.strftime('%H:%M:%S')}] {quem}: {msg}"
    print(linha, file=sys.stderr, flush=True)  # noqa: T201
    if arquivo := os.environ.get("PONTE_LOG_ARQUIVO"):
        try:
            Path(arquivo).parent.mkdir(parents=True, exist_ok=True)
            with open(arquivo, "a", encoding="utf-8") as f:
                f.write(linha + "\n")
        except OSError:
            pass
