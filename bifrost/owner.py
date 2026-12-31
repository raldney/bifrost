"""The owner's go-ahead for a merge or a critical verdict, shared by the CLI and the TUI.

The checks here (a terminal exists, the review exists, a merge is allowed for this phase) run
before anything is asked. The question is answered by `confirm(question) -> bool`: the CLI passes
`ask_terminal` (an `input()` prompt), the TUI passes its modal. The wording, the accepted answers,
the refusal messages and the order of the checks are the CLI's; tests/test_owner_confirm.py pins
them.

`--user-ok` only counts when answered by a person at a terminal. It stops an agent that calls the
CLI from a shell with no terminal; it is NOT a security boundary against whoever already has the
same system user (README, §10).
"""

import getpass
import sqlite3
import sys
from collections.abc import Callable
from pathlib import Path

from bifrost import core, merge

Confirm = Callable[[str], bool]
ACCEPTED = ("y", "yes", "s", "sim")
_NO_TERMINAL = (
    "the user go-ahead requires an interactive terminal: run this command yourself, in the "
    "owner's terminal"
)


def interactive_terminal() -> bool:
    return sys.stdin.isatty() and sys.stdout.isatty()


def system_user() -> str:
    try:
        return getpass.getuser()
    except KeyError, OSError:
        return "unknown"


def terminal_refusal(code: str) -> str:
    """The message when there is no terminal; a code other than the default is shown first."""
    return f"{'' if code == 'BIFROST_ERROR' else f'[{code}] '}{_NO_TERMINAL}"


def question(action: str, review_id: int, phase_id: str) -> str:
    return f"Authorize {action} of review {review_id} (phase {phase_id})? [y/N]: "


def ask_terminal(text: str) -> bool:
    return input(text).strip().lower() in ACCEPTED


def require_owner(
    con: sqlite3.Connection,
    review_id: int,
    *,
    interactive: bool,
    confirm: Confirm,
    action: str = "the critical merge",
    code: str = "BIFROST_ERROR",
) -> None:
    if not interactive:
        raise core.BifrostError(terminal_refusal(code), code=code)
    r = con.execute("SELECT phase_id FROM reviews WHERE id=?", (review_id,)).fetchone()
    if r is None:
        raise core.BifrostError(f"review {review_id} does not exist")
    if not confirm(question(action, review_id, r[0])):
        raise core.BifrostError("not confirmed; nothing was stored")


def is_critical(phase_row: sqlite3.Row, review_row: sqlite3.Row) -> bool:
    """A phase is critical by its own flag, or because its approved review is (a critical path)."""
    level = core._criticality(review_row["criticality"])  # pyright: ignore[reportPrivateUsage]
    return bool(phase_row["critical"]) or level == "critical"


def merge_gate(
    con: sqlite3.Connection, phase_id: str, *, user_ok: bool
) -> tuple[sqlite3.Row, sqlite3.Row]:
    """The checks before a merge is offered: the phase exists, is APPROVED, and a critical one
    carries `user_ok`. Returns (phase, approved review)."""
    f = con.execute("SELECT * FROM phases WHERE id=?", (phase_id,)).fetchone()
    if f is None:
        raise core.BifrostError(f"phase '{phase_id}' does not exist")
    st = core.phase_status(con, phase_id)
    if st != "APPROVED":
        raise core.BifrostError(f"phase {phase_id} is {st}; only APPROVED can be merged")
    r = con.execute(
        "SELECT * FROM reviews WHERE phase_id=? AND verdict='approved' ORDER BY id DESC LIMIT 1",
        (phase_id,),
    ).fetchone()
    if is_critical(f, r) and not user_ok:
        raise core.BifrostError(
            "critical phase: the merge requires --user-ok (the owner's go-ahead)"
        )
    return f, r


def confirm_merge(
    con: sqlite3.Connection,
    repo: Path,
    phase_id: str,
    review_id: int,
    *,
    interactive: bool,
    confirm: Confirm,
    system_user: str,
    action: str = "the merge",
) -> None:
    """The native merge's pre-flight and the owner's answer, in the CLI's order: the approved
    head is checked in git before asking; the answer is recorded as `merge_confirmed` only after
    a yes."""
    merge.prepare(con, repo, phase_id)  # head == approved review, before asking the owner
    require_owner(
        con, review_id, interactive=interactive, confirm=confirm,
        action=action, code="MERGE_NEEDS_OWNER",
    )  # fmt: skip
    record_confirmed(con, phase_id, review_id, system_user=system_user, tty=interactive)


def record_confirmed(
    con: sqlite3.Connection, phase_id: str, review_id: int, *, system_user: str, tty: bool
) -> None:
    core._event(  # pyright: ignore[reportPrivateUsage]
        con, "merge_confirmed", system_user, phase_id, review=review_id, tty=tty
    )  # fmt: skip
