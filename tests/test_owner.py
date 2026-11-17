"""`bifrost.owner`: the owner's go-ahead with an injectable `confirm`. The CLI passes the
terminal prompt; the TUI passes its modal. The checks (terminal, review exists) do not depend on
`confirm`."""

import pytest

from bifrost import core, owner
from tests.test_cli import build_phase_approved

NO_TERMINAL = (
    "the user go-ahead requires an interactive terminal: run this command yourself, in the "
    "owner's terminal"
)


@pytest.fixture
def review_con(repo, tmp_path):
    db, _script, _trail = build_phase_approved(repo, tmp_path, critical=False)
    con = core.open_db(db)
    review = con.execute("SELECT id FROM reviews WHERE phase_id='a'").fetchone()[0]
    yield con, review
    con.close()


def test_question_text_is_the_cli_prompt_without_the_brackets(review_con):
    con, review = review_con
    asked: list[str] = []

    def confirm(question: str) -> bool:
        asked.append(question)
        return True

    owner.require_owner(
        con, review, interactive=True, confirm=confirm, action="the merge", code="MERGE_NEEDS_OWNER"
    )
    assert asked == [f"Authorize the merge of review {review} (phase a)? [y/N]: "]


def test_confirm_false_is_refused_and_nothing_is_asked_twice(review_con):
    con, review = review_con
    calls: list[str] = []

    def confirm(question: str) -> bool:
        calls.append(question)
        return False

    with pytest.raises(core.BifrostError, match=r"^not confirmed; nothing was stored$"):
        owner.require_owner(con, review, interactive=True, confirm=confirm)
    assert len(calls) == 1


def test_not_interactive_refuses_without_calling_confirm(review_con):
    con, review = review_con

    def confirm(question: str) -> bool:
        raise AssertionError("confirm must not run without a terminal")

    with pytest.raises(core.BifrostError) as e:
        owner.require_owner(
            con, review, interactive=False, confirm=confirm,
            action="the merge", code="MERGE_NEEDS_OWNER",
        )  # fmt: skip
    assert str(e.value) == f"[MERGE_NEEDS_OWNER] {NO_TERMINAL}"
    assert e.value.code == "MERGE_NEEDS_OWNER"


def test_missing_review_is_refused_before_confirm(review_con):
    con, _review = review_con

    def confirm(question: str) -> bool:
        raise AssertionError("confirm must not run for a missing review")

    with pytest.raises(core.BifrostError, match=r"^review 999999 does not exist$"):
        owner.require_owner(con, 999999, interactive=True, confirm=confirm)


@pytest.mark.parametrize("reply", ["y", "yes", "s", "sim", " SIM "])
def test_terminal_prompt_accepts_the_same_answers_as_the_cli(monkeypatch, reply):
    monkeypatch.setattr("builtins.input", lambda _prompt: reply)
    assert owner.ask_terminal("? ") is True


@pytest.mark.parametrize("reply", ["", "n", "no", "nao", " "])
def test_terminal_prompt_refuses_other_answers(monkeypatch, reply):
    monkeypatch.setattr("builtins.input", lambda _prompt: reply)
    assert owner.ask_terminal("? ") is False


def test_terminal_prompt_writes_the_question_it_is_given(monkeypatch):
    seen: list[str] = []
    monkeypatch.setattr("builtins.input", lambda prompt: seen.append(prompt) or "n")
    owner.ask_terminal("Authorize x? [y/N]: ")
    assert seen == ["Authorize x? [y/N]: "]
