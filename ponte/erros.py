"""ponte errors, in a neutral module so `config` and `core` do not import each other in a cycle."""


class ErroPonte(Exception):
    """Operation refused by a guard; the message says what to fix.

    `codigo` is short and stable (for example `PHASE_BLOCKED`): automation should decide by the
    code, not by the message text, which may be reworded. Without an explicit code it is
    `PONTE_ERROR`."""

    codigo: str

    def __init__(self, mensagem: str = "", *, codigo: str = "PONTE_ERROR") -> None:
        super().__init__(mensagem)
        self.codigo = codigo
