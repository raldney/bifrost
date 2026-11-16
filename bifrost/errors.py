"""bifrost errors, in a neutral module so `config` and `core` do not import each other."""


class BifrostError(Exception):
    """Operation refused by a guard; the message says what to fix.

    `code` is short and stable (for example `PHASE_BLOCKED`): automation should decide by the
    code, not by the message text, which may be reworded. Without an explicit code it is
    `BIFROST_ERROR`."""

    code: str

    def __init__(self, message: str = "", *, code: str = "BIFROST_ERROR") -> None:
        super().__init__(message)
        self.code = code
