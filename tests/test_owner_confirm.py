"""Pins the CLI's owner go-ahead (`cli._confirm_human_ok`): the prompt text, the accepted answers,
the refusal messages and their codes, and the order of the checks. These tests were written
against the code before the refactor to an injectable `confirm`; they must stay green unchanged."""

import pytest

from bifrost import cli, core
from tests.test_cli import build_phase_approved

NO_TERMINAL = (
    "the user go-ahead requires an interactive terminal: run this command yourself, in the "
    "owner's terminal"
)


@pytest.fixture
def review_row(repo, tmp_path):
    db, _script, _trail = build_phase_approved(repo, tmp_path, critical=False)
    con = core.open_db(db)
    review = con.execute("SELECT id FROM reviews WHERE phase_id='a'").fetchone()[0]
    yield con, review
    con.close()


def _answer(monkeypatch, reply):
    prompts: list[str] = []

    def fake_input(prompt):
        prompts.append(prompt)
        return reply

    monkeypatch.setattr("builtins.input", fake_input)
    return prompts


def test_prompt_text_is_pinned(review_row, monkeypatch):
    con, review = review_row
    monkeypatch.setattr(cli, "_interactive_terminal", lambda: True)
    prompts = _answer(monkeypatch, "y")
    cli._confirm_human_ok(con, review, action="the merge", code="MERGE_NEEDS_OWNER")  # pyright: ignore[reportPrivateUsage]
    assert prompts == [f"Authorize the merge of review {review} (phase a)? [y/N]: "]


def test_default_action_prompt_text_is_pinned(review_row, monkeypatch):
    con, review = review_row
    monkeypatch.setattr(cli, "_interactive_terminal", lambda: True)
    prompts = _answer(monkeypatch, "y")
    cli._confirm_human_ok(con, review)  # pyright: ignore[reportPrivateUsage]
    assert prompts == [f"Authorize the critical merge of review {review} (phase a)? [y/N]: "]


@pytest.mark.parametrize("reply", ["y", "Y", "yes", "YES", " s ", "sim", "Sim\n"])
def test_accepted_answers_pass(review_row, monkeypatch, reply):
    con, review = review_row
    monkeypatch.setattr(cli, "_interactive_terminal", lambda: True)
    _answer(monkeypatch, reply)
    cli._confirm_human_ok(con, review)  # pyright: ignore[reportPrivateUsage]


@pytest.mark.parametrize("reply", ["", "n", "no", "nao", "ye", "true", "1", " "])
def test_other_answers_are_refused_with_pinned_message(review_row, monkeypatch, reply):
    con, review = review_row
    monkeypatch.setattr(cli, "_interactive_terminal", lambda: True)
    _answer(monkeypatch, reply)
    with pytest.raises(core.BifrostError, match=r"^not confirmed; nothing was stored$") as e:
        cli._confirm_human_ok(con, review)  # pyright: ignore[reportPrivateUsage]
    assert e.value.code == "BIFROST_ERROR"


def test_non_terminal_refusal_text_and_default_code(review_row, monkeypatch):
    con, review = review_row
    monkeypatch.setattr(cli, "_interactive_terminal", lambda: False)
    with pytest.raises(core.BifrostError) as e:
        cli._confirm_human_ok(con, review)  # pyright: ignore[reportPrivateUsage]
    assert str(e.value) == NO_TERMINAL
    assert e.value.code == "BIFROST_ERROR"


def test_non_terminal_refusal_carries_code_prefix(review_row, monkeypatch):
    con, review = review_row
    monkeypatch.setattr(cli, "_interactive_terminal", lambda: False)
    with pytest.raises(core.BifrostError) as e:
        cli._confirm_human_ok(  # pyright: ignore[reportPrivateUsage]
            con, review, action="the merge", code="MERGE_NEEDS_OWNER"
        )
    assert str(e.value) == f"[MERGE_NEEDS_OWNER] {NO_TERMINAL}"
    assert e.value.code == "MERGE_NEEDS_OWNER"


def test_terminal_check_runs_before_review_lookup(review_row, monkeypatch):
    """Without a terminal the refusal wins even when the review does not exist."""
    con, _review = review_row
    monkeypatch.setattr(cli, "_interactive_terminal", lambda: False)
    with pytest.raises(core.BifrostError) as e:
        cli._confirm_human_ok(con, 999999)  # pyright: ignore[reportPrivateUsage]
    assert str(e.value) == NO_TERMINAL


def test_missing_review_is_refused_before_prompting(review_row, monkeypatch):
    con, _review = review_row
    monkeypatch.setattr(cli, "_interactive_terminal", lambda: True)
    prompts = _answer(monkeypatch, "y")
    with pytest.raises(core.BifrostError, match=r"^review 999999 does not exist$"):
        cli._confirm_human_ok(con, 999999)  # pyright: ignore[reportPrivateUsage]
    assert prompts == []
