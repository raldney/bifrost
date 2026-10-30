"""Configuração por repositório: `<repo>/.ponte/config.toml`, lida com `tomllib`.

Arquivo ausente = padrões genéricos. Chave desconhecida ou valor inválido é erro que cita a chave
e o arquivo; nunca se ignora em silêncio.
"""

import re
import tomllib
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, cast

from ponte.erros import ErroPonte

ARQUIVO = Path(".ponte") / "config.toml"
# Sempre críticos, o config não os remove: quem os edita muda as próprias travas do ponte.
EMBUTIDOS_CRITICOS = (
    ARQUIVO.as_posix(),
    (Path(".ponte") / "estado.jsonl").as_posix(),
    (Path(".ponte") / "memoria.jsonl").as_posix(),
)
BRANCH_PADRAO = r"feat/[a-z0-9]+-(?P<fase>.+)"


@dataclass(frozen=True)
class Config:
    # item com "/" final = prefixo de diretório; sem "/" final = caminho de arquivo exato
    criticos: tuple[str, ...] = ()
    branches_protegidas: frozenset[str] = frozenset({"main", "master"})
    integrar: Path | None = None  # script de integração, relativo ao repo
    fichas_glob: str = "ut-*.md"
    specs_glob: str = "SPEC-*.md"
    comum: Path = Path("_comum.md")  # regras de execução comuns, ao lado das fichas
    branch_padrao: str = BRANCH_PADRAO  # regex com o grupo `fase`
    limite_agentes: int = 3
    max_rodadas: int = 3  # devoluções (changes_requested) por fase antes de chamar o dono
    touches_vazio: str = "recusar"  # fase sem `touches`: "recusar" (padrão) ou "livre"

    def e_critico(self, arquivo: str) -> bool:
        """`criticos`: item terminado em "/" casa tudo sob o diretório; os demais, só o arquivo.
        Somam-se os embutidos (`.ponte/*` e o script `integrar`), que o config não desliga."""
        embutidos = EMBUTIDOS_CRITICOS + ((self.integrar.as_posix(),) if self.integrar else ())
        return arquivo in embutidos or any(
            arquivo.startswith(c) if c.endswith("/") else arquivo == c for c in self.criticos
        )


def _inteiro(chave: str, valor: Any) -> int:
    if isinstance(valor, bool) or not isinstance(valor, int) or valor < 1:
        raise ValueError(f"'{chave}' deve ser um inteiro >= 1, veio {valor!r}")
    return valor


def _texto(chave: str, valor: Any) -> str:
    if not isinstance(valor, str) or not valor.strip():
        raise ValueError(f"'{chave}' deve ser um texto não vazio, veio {valor!r}")
    return valor


def _lista(chave: str, valor: Any) -> list[str]:
    if isinstance(valor, list):
        itens = cast(list[Any], valor)  # só se confere o tipo de cada item logo abaixo
        if all(isinstance(x, str) for x in itens):
            return [x for x in itens if isinstance(x, str)]
    raise ValueError(f"'{chave}' deve ser uma lista de textos, veio {valor!r}")


def _itens(chave: str, valor: Any) -> list[str]:
    itens = _lista(chave, valor)
    if any(not x.strip() for x in itens):
        raise ValueError(f"'{chave}' não aceita item vazio ou só espaços, veio {valor!r}")
    return itens


def _caminho_relativo(chave: str, valor: Any) -> Path:
    caminho = Path(_texto(chave, valor))
    if caminho.is_absolute() or ".." in caminho.parts:
        raise ValueError(
            f"'{chave}' deve ser um caminho relativo ao repo, sem '..' "
            f"(veio {valor!r}); o script precisa ficar dentro do repositório"
        )
    return caminho


def _regex(chave: str, valor: Any) -> str:
    padrao = _texto(chave, valor)
    try:
        compilado = re.compile(padrao)
    except re.error as e:
        raise ValueError(f"'{chave}' não é uma regex válida ({e})") from e
    if "fase" not in compilado.groupindex:
        raise ValueError(f"'{chave}' precisa do grupo nomeado (?P<fase>...), veio {padrao!r}")
    return padrao


def _touches_vazio(chave: str, valor: Any) -> str:
    if valor not in ("recusar", "livre"):
        raise ValueError(f'\'{chave}\' deve ser "recusar" ou "livre", veio {valor!r}')
    return str(valor)


def _tupla_de_itens(chave: str, valor: Any) -> tuple[str, ...]:
    return tuple(_itens(chave, valor))


def _conjunto_de_itens(chave: str, valor: Any) -> frozenset[str]:
    return frozenset(_itens(chave, valor))


_LEITORES: dict[str, Callable[[str, Any], Any]] = {
    "criticos": _tupla_de_itens,
    "branches_protegidas": _conjunto_de_itens,
    "integrar": _caminho_relativo,
    "fichas_glob": _texto,
    "specs_glob": _texto,
    "comum": _caminho_relativo,
    "branch_padrao": _regex,
    "limite_agentes": _inteiro,
    "max_rodadas": _inteiro,
    "touches_vazio": _touches_vazio,
}


def carregar(repo: Path) -> Config:
    """Lê `<repo>/.ponte/config.toml`; sem o arquivo, devolve os padrões."""
    arquivo = repo / ARQUIVO
    if not arquivo.is_file():
        return Config()
    try:
        bruto = tomllib.loads(arquivo.read_text(encoding="utf-8"))
    except tomllib.TOMLDecodeError as e:
        raise ErroPonte(f"{arquivo}: TOML inválido ({e})", codigo="CONFIG_INVALIDA") from e
    desconhecidas = sorted(set(bruto) - set(_LEITORES))
    if desconhecidas:
        raise ErroPonte(
            f"{arquivo}: chave desconhecida '{desconhecidas[0]}' "
            f"(chaves válidas: {', '.join(_LEITORES)})",
            codigo="CONFIG_INVALIDA",
        )
    try:
        valores = {k: _LEITORES[k](k, v) for k, v in bruto.items()}
    except ValueError as e:
        raise ErroPonte(f"{arquivo}: {e}", codigo="CONFIG_INVALIDA") from e
    return Config(**valores)
