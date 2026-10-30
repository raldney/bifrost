"""`ponte init`: prepara um repositório git para usar o ponte.

Só escreve dentro do repositório alvo (`.ponte/config.toml` e `.gitignore`); nunca registra clientes
MCP nem toca configuração de usuário (isso é do `ponte connect`).
"""

import dataclasses
import json
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, cast

from ponte import config
from ponte.erros import ErroPonte

LINHA_IGNORADA = ".claude/worktrees/"

# Uma descrição por chave da Config; o teste exige que toda chave do dataclass esteja aqui.
_DESCRICOES: dict[str, str] = {
    "criticos": (
        'Caminhos que tornam o review crítico (o merge exige --user-ok). Item com "/" final = '
        'prefixo de diretório; sem "/" final = arquivo exato.'
    ),
    "branches_protegidas": "Branches de onde request_review recusa pedir review.",
    "integrar": (
        "Script de integração usado por `ponte merge` (relativo ao repo, sem ..). Sem padrão; "
        "exemplo:"
    ),
    "fichas_glob": "Padrão dos arquivos de ficha lidos por `ponte plan`.",
    "specs_glob": "Padrão dos arquivos de spec lidos por `ponte plan`.",
    "comum": "Regras de execução comuns, relativo ao diretório das fichas.",
    "branch_padrao": "Regex do branch da fase; o grupo nomeado (?P<fase>...) é obrigatório.",
    "limite_agentes": "Fases em andamento ao mesmo tempo (inteiro >= 1).",
    "max_rodadas": "Devoluções por fase antes de chamar o dono (inteiro >= 1).",
    "touches_vazio": (
        'Fase sem `touches` e com arquivos no review: "recusar" (seguro) ou "livre" (sem checagem).'
    ),
}
_EXEMPLOS = {"integrar": "tools/integrar.sh"}


def _valor(v: Any) -> str:
    if isinstance(v, frozenset):
        return json.dumps(sorted(cast(frozenset[str], v)))
    if isinstance(v, tuple):
        return json.dumps(list(cast(tuple[str, ...], v)))
    return json.dumps(str(v)) if isinstance(v, Path) else json.dumps(v)


def modelo_config() -> str:
    """Texto do config.toml: todas as chaves, comentadas, com o padrão (ou um exemplo)."""
    padroes = config.Config()
    linhas = [
        "# Configuração do ponte para este repositório.",
        "# Tudo abaixo está comentado e mostra o padrão: descomente só o que quiser mudar.",
        "# Chave desconhecida ou valor inválido é erro (o ponte não ignora em silêncio).",
        "",
    ]
    for campo in dataclasses.fields(config.Config):
        atual = getattr(padroes, campo.name)
        valor = _valor(_EXEMPLOS[campo.name] if atual is None else atual)
        linhas += [f"# {_DESCRICOES[campo.name]}", f"# {campo.name} = {valor}", ""]
    return "\n".join(linhas)


@dataclass
class Resultado:
    repo: Path
    config_criada: bool = False
    gitignore_alterado: bool = False
    avisos: list[str] = field(default_factory=list[str])


def _git(repo: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", str(repo), *args], capture_output=True, text=True, check=False
    )


def _acrescentar_gitignore(repo: Path) -> bool:
    arquivo = repo / ".gitignore"
    texto = arquivo.read_text(encoding="utf-8") if arquivo.is_file() else ""
    if any(x.strip().strip("/") == LINHA_IGNORADA.strip("/") for x in texto.splitlines()):
        return False
    separador = "" if not texto or texto.endswith("\n") else "\n"
    arquivo.write_text(f"{texto}{separador}{LINHA_IGNORADA}\n", encoding="utf-8")
    return True


def iniciar(repo: Path, *, forcar: bool = False) -> Resultado:
    """Prepara `repo`. Idempotente: não sobrescreve o config existente sem `forcar`."""
    if not repo.is_dir() or _git(repo, "rev-parse", "--git-dir").returncode != 0:
        raise ErroPonte(f"{repo} não é um repositório git (rode `git init` antes)")
    topo = _git(repo, "rev-parse", "--show-toplevel").stdout.strip()
    raiz = Path(topo) if topo else repo
    r = Resultado(repo=raiz)
    if _git(raiz, "remote", "get-url", "origin").returncode != 0:
        r.avisos.append(
            "o repositório não tem `origin`: o ponte precisa de uma branch de integração "
            "(base_branch) publicada; configure com `git remote add origin <url>`"
        )
    arquivo = raiz / config.ARQUIVO
    if forcar or not arquivo.exists():
        arquivo.parent.mkdir(parents=True, exist_ok=True)
        arquivo.write_text(modelo_config(), encoding="utf-8")
        r.config_criada = True
    r.gitignore_alterado = _acrescentar_gitignore(raiz)
    return r
