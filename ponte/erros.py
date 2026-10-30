"""Erros do ponte, em módulo neutro para `config` e `core` não se importarem em ciclo."""


class ErroPonte(Exception):
    """Operação recusada por uma trava; a mensagem diz o que corrigir."""
