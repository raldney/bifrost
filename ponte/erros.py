"""Erros do ponte, em módulo neutro para `config` e `core` não se importarem em ciclo."""


class ErroPonte(Exception):
    """Operação recusada por uma trava; a mensagem diz o que corrigir.

    `codigo` é curto e estável (por exemplo `FASE_BLOQUEADA`): quem automatiza decide pelo código,
    não pelo texto da mensagem, que pode ser reescrito. Sem código explícito vale `ERRO_PONTE`."""

    codigo: str

    def __init__(self, mensagem: str = "", *, codigo: str = "ERRO_PONTE") -> None:
        super().__init__(mensagem)
        self.codigo = codigo
