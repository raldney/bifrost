"""The critical actions in the app (`m` merge, `a` abandon) driven with Pilot against temporary git
repositories and real state databases. A merge from the app must leave the same git and database
state as the CLI on an identical twin repository. Skipped without the `tui` extra."""

import asyncio
import shlex
import subprocess
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

pytest.importorskip("textual")

from textual.pilot import Pilot
from textual.widgets import RichLog

from bifrost import cli, core, owner
from bifrost.tui import actions, dialogs, themes
from bifrost.tui.app import BifrostApp
from bifrost.tui.themes import NORDIC
from tests.conftest import commit_file, git, phase, settle_workers

PID = "merge-9f8e7d6c"
DB_NAME = "state.db"


@pytest.fixture(autouse=True)
def app_runs_in_a_terminal(monkeypatch: pytest.MonkeyPatch) -> None:
    """The app itself refuses to start without a TTY (T2), so the owner's answer in the app comes
    from a terminal. Tests that need the refusal override this."""
    monkeypatch.setattr(owner, "interactive_terminal", lambda: True)


def run(scenario: Callable[[], Any]) -> Any:
    return asyncio.run(scenario())


def make_repo(root: Path) -> Path:
    """The same repository as the `repo` fixture, under `root` (twins need two of them)."""
    origin = root / "origem.git"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(origin)], check=True)
    clone = root / "projeto"
    subprocess.run(["git", "clone", "-q", str(origin), str(clone)], check=True)
    git(clone, "config", "user.email", "t@t")
    git(clone, "config", "user.name", "t")
    git(clone, "checkout", "-q", "-b", "main")
    commit_file(clone, "README.md", "base\n", "base")
    git(clone, "push", "-q", "origin", "main")
    git(clone, "branch", "integ")
    git(clone, "push", "-q", "origin", "integ")
    return clone


def build(root: Path, db: Path, *, stage: str = "approved", critical: bool = False) -> Path:
    """A repository with phase `a` on base `integ`, and an integration checkout (a worktree of
    `integ`) configured for the merge. `stage` says how far the phase got: "open" (no worktree, so
    the repository is unknown), "review" (requested, not decided) or "approved". `critical` sets
    the phase's own flag. Returns the repository."""
    repo = make_repo(root)
    con = core.open_db(db)
    try:
        phase(con, "a", touches=("a.txt",), critical=critical)
        if stage == "open":
            return repo
        integ = root / "integracao"
        git(repo, "worktree", "add", "-q", str(integ), "integ")
        (repo / ".bifrost").mkdir()
        (repo / ".bifrost" / "config.toml").write_text(
            f'[merge]\nworktree = "{integ}"\nchecks = []\n'
        )
        started = core.start_phase(con, repo, "g1", "a", fetch=False)
        commit_file(Path(started["worktree"]), "a.txt")
        review = core.request_review(con, Path(started["worktree"]), "g1", "r", "ok")
        if stage == "approved":
            core.claim_review(con, "c1", int(review["review"]))
            core.submit_review(con, repo, "c1", int(review["review"]), "approved")
    finally:
        con.close()
    return repo


def integration(repo: Path) -> Path:
    return repo.parent / "integracao"


def snapshot(repo: Path, db: Path) -> dict[str, Any]:
    con = core.open_db(db)
    try:
        merged = con.execute("SELECT merged_sha FROM phases WHERE id='a'").fetchone()[0]
        verdicts = [
            r[0] for r in con.execute("SELECT verdict FROM reviews WHERE phase_id='a' ORDER BY id")
        ]
        kinds = [r[0] for r in con.execute("SELECT kind FROM events ORDER BY id")]
        return {
            "merged_sha": merged,
            "verdicts": verdicts,
            "kinds": kinds,
            "status": core.phase_status(con, "a"),
            "integ_head": git(integration(repo), "rev-parse", "HEAD"),
            "origin_integ": git(repo, "rev-parse", "origin/integ"),
        }
    finally:
        con.close()


def make_app(state: Path) -> BifrostApp:
    return BifrostApp(
        state_root=state,
        registry=state.parent / "projects.toml",
        appearance=themes.Appearance(theme=NORDIC, ascii_only=False, forced=False),
        project=PID,
        poll_interval=60.0,
    )


def place(db_source: Path, state: Path) -> Path:
    """The app finds a project by its state directory: the database goes there."""
    target = state / PID / DB_NAME
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(db_source.read_bytes())
    return target


async def until(pilot: Pilot[None], condition: Callable[[], bool], timeout: float = 15.0) -> None:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while not condition():
        if loop.time() > deadline:
            raise AssertionError("timed out waiting for the app")
        await pilot.pause(0.05)


async def settle(app: BifrostApp, pilot: Pilot[None]) -> None:
    await settle_workers(app, pilot)


async def finished(app: BifrostApp, pilot: Pilot[None]) -> None:
    await until(pilot, lambda: not app._writing and not is_dialog(app))  # pyright: ignore[reportPrivateUsage]
    await settle(app, pilot)


def is_dialog(app: BifrostApp) -> bool:
    return isinstance(app.screen, dialogs.ConfirmScreen)


def pane(app: BifrostApp) -> str:
    log = app.query_one("#action-log", RichLog)
    return " ".join("\n".join(strip.text for strip in log.lines).split())


def dialog_text(app: BifrostApp, selector: str) -> str:
    return str(app.screen.query_one(selector).content)  # pyright: ignore[reportAttributeAccessIssue]


# ── merge: the same result as the CLI on a twin ───────────────────────────────────────────────


def test_merge_in_the_app_matches_the_cli_on_a_twin(tmp_path, monkeypatch):
    cli_root = tmp_path / "cli"
    cli_root.mkdir()
    cli_db = cli_root / "s.db"
    cli_repo = build(cli_root, cli_db)
    monkeypatch.setattr(cli, "_interactive_terminal", lambda: True)
    monkeypatch.setattr("builtins.input", lambda _prompt: "y")
    assert cli.main(["--repo", str(cli_repo), "--db", str(cli_db), "merge", "a"]) == 0

    tui_root = tmp_path / "tui"
    tui_root.mkdir()
    tui_repo = build(tui_root, tui_root / "source.db")
    state = tui_root / "state"
    tui_db = place(tui_root / "source.db", state)

    async def scenario() -> None:
        app = make_app(state)
        async with app.run_test(size=(120, 40)) as pilot:
            await settle(app, pilot)
            await pilot.press("m")
            await until(pilot, lambda: is_dialog(app))
            await pilot.press("y")
            await finished(app, pilot)

    run(scenario)

    cli_state = snapshot(cli_repo, cli_db)
    tui_state = snapshot(tui_repo, tui_db)
    assert tui_state["status"] == cli_state["status"] == "MERGED"
    assert tui_state["verdicts"] == cli_state["verdicts"] == ["merged"]
    assert tui_state["kinds"] == cli_state["kinds"]
    assert "merge_confirmed" in tui_state["kinds"]
    assert tui_state["merged_sha"] is not None and cli_state["merged_sha"] is not None
    for repo, state_of in ((cli_repo, cli_state), (tui_repo, tui_state)):
        assert state_of["origin_integ"] == state_of["integ_head"]
        assert git(repo, "rev-list", "--parents", "-n1", "origin/integ").count(" ") == 2
    assert git(cli_repo, "log", "-1", "--format=%s", "origin/integ") == git(
        tui_repo, "log", "-1", "--format=%s", "origin/integ"
    )
    assert git(cli_repo, "rev-parse", "origin/integ^{tree}") == git(
        tui_repo, "rev-parse", "origin/integ^{tree}"
    )
    assert "merge_confirmed" in tui_state["kinds"]


def test_merge_modal_shows_phase_review_base_head_and_the_cli_command(tmp_path):
    db = tmp_path / "source.db"
    repo = build(tmp_path, db)
    state = tmp_path / "state"
    place(db, state)
    con = core.open_db(db)
    review = con.execute("SELECT id, head_sha FROM reviews WHERE phase_id='a'").fetchone()
    con.close()

    async def scenario() -> tuple[str, str, str]:
        app = make_app(state)
        async with app.run_test(size=(120, 40)) as pilot:
            await settle(app, pilot)
            await pilot.press("m")
            await until(pilot, lambda: is_dialog(app))
            texts = (
                dialog_text(app, "#dialog-title"),
                dialog_text(app, "#dialog-effect"),
                dialog_text(app, "#dialog-command"),
            )
            await pilot.press("escape")
            await finished(app, pilot)
            return texts

    title, effect, command = run(scenario)
    assert title == f"Authorize the merge of review {review[0]} (phase a)? [y/N]: "
    assert f"review {review[0]} · base integ · head {review[1][:8]}" in effect
    assert command.endswith("merge a") and "--db" in command
    assert repo.is_dir()


@pytest.mark.parametrize("cancel_key", ["n", "escape"])
def test_cancelled_merge_writes_nothing(tmp_path, cancel_key):
    db = tmp_path / "source.db"
    repo = build(tmp_path, db)
    state = tmp_path / "state"
    placed = place(db, state)
    before = snapshot(repo, placed)

    async def scenario() -> str:
        app = make_app(state)
        async with app.run_test(size=(120, 40)) as pilot:
            await settle(app, pilot)
            await pilot.press("m")
            await until(pilot, lambda: is_dialog(app))
            await pilot.press(cancel_key)
            await finished(app, pilot)
            return pane(app)

    text = run(scenario)
    assert "not confirmed; nothing was stored" in text
    assert snapshot(repo, placed) == before


def test_enter_does_not_confirm_a_merge(tmp_path):
    db = tmp_path / "source.db"
    repo = build(tmp_path, db)
    state = tmp_path / "state"
    placed = place(db, state)
    before = snapshot(repo, placed)

    async def scenario() -> bool:
        app = make_app(state)
        async with app.run_test(size=(120, 40)) as pilot:
            await settle(app, pilot)
            await pilot.press("m")
            await until(pilot, lambda: is_dialog(app))
            await pilot.press("enter")
            await pilot.pause()
            still_open = is_dialog(app)
            await pilot.press("escape")
            await finished(app, pilot)
            return still_open

    assert run(scenario) is True
    assert snapshot(repo, placed) == before


def test_merge_conflict_is_shown_and_nothing_is_marked_merged(tmp_path):
    db = tmp_path / "source.db"
    repo = build(tmp_path, db)
    commit_file(integration(repo), "a.txt", "outro\n", "conflita")
    git(integration(repo), "push", "-q", "origin", "integ")
    state = tmp_path / "state"
    placed = place(db, state)
    before = snapshot(repo, placed)

    async def scenario() -> tuple[str, bool]:
        app = make_app(state)
        async with app.run_test(size=(120, 40)) as pilot:
            await settle(app, pilot)
            await pilot.press("m")
            await until(pilot, lambda: is_dialog(app))
            await pilot.press("y")
            await finished(app, pilot)
            alive = app.is_running
            await pilot.press("q")
            return pane(app), alive

    text, alive = run(scenario)
    assert alive
    assert "[MERGE_CONFLICT]" in text
    after = snapshot(repo, placed)
    assert after["merged_sha"] is None
    # the approved review stays; bifrost hands the phase back to its author with the conflict
    assert before["verdicts"] == ["approved"]
    assert after["verdicts"] == ["approved", "changes_requested"]
    assert after["integ_head"] == before["integ_head"]
    assert "merge_confirmed" in after["kinds"]  # the owner did confirm; the git step refused
    assert after["kinds"][-2:] == ["merge_confirmed", "review_decided"]
    assert git(integration(repo), "status", "--porcelain") == ""


def test_non_terminal_at_action_time_refuses_with_the_cli_message(tmp_path, monkeypatch, capsys):
    db = tmp_path / "source.db"
    repo = build(tmp_path, db)
    state = tmp_path / "state"
    placed = place(db, state)
    before = snapshot(repo, placed)
    monkeypatch.setattr(owner, "interactive_terminal", lambda: False)

    async def scenario() -> tuple[str, bool]:
        app = make_app(state)
        async with app.run_test(size=(120, 40)) as pilot:
            await settle(app, pilot)
            await pilot.press("m")
            await finished(app, pilot)
            return pane(app), is_dialog(app)

    text, opened = run(scenario)
    refusal = owner.terminal_refusal("MERGE_NEEDS_OWNER")
    assert refusal in text
    assert opened is False
    assert snapshot(repo, placed) == before

    monkeypatch.setattr(cli, "_interactive_terminal", lambda: False)
    assert cli.main(["--repo", str(repo), "--db", str(placed), "merge", "a"]) == 1
    assert refusal in capsys.readouterr().err


def test_merge_is_hidden_unless_the_phase_is_approved(tmp_path):
    db = tmp_path / "source.db"
    build(tmp_path, db, stage="review")
    state = tmp_path / "state"
    place(db, state)

    async def scenario() -> tuple[bool | None, bool]:
        app = make_app(state)
        async with app.run_test(size=(120, 40)) as pilot:
            await settle(app, pilot)
            offered = app.check_action("merge", ())
            await pilot.press("m")
            await pilot.pause()
            return offered, isinstance(app.screen, dialogs.ConfirmScreen)

    offered, opened = run(scenario)
    assert offered is False and not opened


def test_merge_is_hidden_when_the_repository_is_unknown(tmp_path):
    db = tmp_path / "source.db"
    build(tmp_path, db, stage="open")
    state = tmp_path / "state"
    place(db, state)

    async def scenario() -> tuple[bool | None, bool]:
        app = make_app(state)
        async with app.run_test(size=(120, 40)) as pilot:
            await settle(app, pilot)
            offered = app.check_action("merge", ())
            await pilot.press("m")
            await pilot.pause()
            return offered, isinstance(app.screen, dialogs.ConfirmScreen)

    offered, opened = run(scenario)
    assert offered is False and not opened


# ── a critical phase: the owner types its id, then y ──────────────────────────────────────────


def critical_world(tmp_path: Path, *, by_review: bool = False) -> tuple[Path, Path, Path]:
    """An approved critical phase. `by_review`: the phase's flag is off and its approved review
    carries the criticality (a critical path). Returns (repository, placed db, state dir)."""
    db = tmp_path / "source.db"
    repo = build(tmp_path, db, critical=not by_review)
    if by_review:
        con = core.open_db(db)
        try:
            con.execute("UPDATE reviews SET criticality='critical' WHERE phase_id='a'")
            con.commit()
        finally:
            con.close()
    state = tmp_path / "state"
    return repo, place(db, state), state


def test_critical_phase_merges_once_the_id_is_typed_then_y(tmp_path):
    repo, placed, state = critical_world(tmp_path)

    async def scenario() -> None:
        app = make_app(state)
        async with app.run_test(size=(120, 40)) as pilot:
            await settle(app, pilot)
            await pilot.press("m")
            await until(pilot, lambda: is_dialog(app))
            await pilot.press("a", "enter")
            await pilot.press("y")
            await finished(app, pilot)

    run(scenario)
    after = snapshot(repo, placed)
    assert after["status"] == "MERGED"
    assert after["verdicts"] == ["merged"]  # the approved review's verdict becomes merged
    assert "merge_confirmed" in after["kinds"]


def test_critical_phase_is_criticality_from_the_review_too(tmp_path):
    repo, placed, state = critical_world(tmp_path, by_review=True)

    async def scenario() -> bool:
        app = make_app(state)
        async with app.run_test(size=(120, 40)) as pilot:
            await settle(app, pilot)
            await pilot.press("m")
            await until(pilot, lambda: is_dialog(app))
            has_field = len(app.screen.query("Input")) == 1
            await pilot.press("a", "enter")
            await pilot.press("y")
            await finished(app, pilot)
            return has_field

    assert run(scenario) is True
    assert snapshot(repo, placed)["status"] == "MERGED"


def test_critical_dialog_names_the_phase_and_the_user_ok_cli_line(tmp_path):
    _, _, state = critical_world(tmp_path)

    async def scenario() -> tuple[str, str]:
        app = make_app(state)
        async with app.run_test(size=(120, 40)) as pilot:
            await settle(app, pilot)
            await pilot.press("m")
            await until(pilot, lambda: is_dialog(app))
            texts = (dialog_text(app, "#dialog-effect"), dialog_text(app, "#dialog-command"))
            await pilot.press("escape")
            await finished(app, pilot)
            return texts

    effect, command = run(scenario)
    assert "critical" in effect
    assert command.endswith("merge a --user-ok")


@pytest.mark.parametrize("typed", ["", "A", "ab"])
def test_critical_merge_with_a_wrong_id_and_y_writes_nothing(tmp_path, typed):
    repo, placed, state = critical_world(tmp_path)
    before = snapshot(repo, placed)

    async def scenario() -> tuple[bool, str]:
        app = make_app(state)
        async with app.run_test(size=(120, 40)) as pilot:
            await settle(app, pilot)
            await pilot.press("m")
            await until(pilot, lambda: is_dialog(app))
            if typed:
                await pilot.press(*typed)
            await pilot.press("enter")
            await pilot.pause()
            error = dialog_text(app, "#dialog-error")
            # with the field still focused, `y` is typed into it: take the focus off it first,
            # so that the `y` binding itself is what gets checked
            app.screen.set_focus(None)
            await pilot.press("y")
            await pilot.pause()
            still_open = is_dialog(app)
            await pilot.press("escape")
            await finished(app, pilot)
            return still_open, error

    still_open, error = run(scenario)
    assert still_open is True
    assert error == "type a exactly to confirm the merge"
    assert snapshot(repo, placed) == before


@pytest.mark.parametrize("cancel_key", ["escape", "enter_then_escape"])
def test_critical_merge_cancelled_writes_nothing(tmp_path, cancel_key):
    repo, placed, state = critical_world(tmp_path)
    before = snapshot(repo, placed)

    async def scenario() -> str:
        app = make_app(state)
        async with app.run_test(size=(120, 40)) as pilot:
            await settle(app, pilot)
            await pilot.press("m")
            await until(pilot, lambda: is_dialog(app))
            if cancel_key == "enter_then_escape":
                await pilot.press("a", "enter")
            await pilot.press("escape")
            await finished(app, pilot)
            return pane(app)

    text = run(scenario)
    assert "not confirmed; nothing was stored" in text
    assert snapshot(repo, placed) == before


def test_critical_merge_without_a_yes_from_the_owner_writes_nothing(tmp_path):
    db = tmp_path / "source.db"
    repo = build(tmp_path, db, critical=True)
    before = snapshot(repo, db)
    asked: list[actions.Preview] = []

    def ask(_question: str, preview: actions.Preview) -> bool:
        asked.append(preview)
        return False

    with pytest.raises(core.BifrostError, match="not confirmed"):
        actions.merge(db, repo, "a", ask=ask)
    assert [p.typed for p in asked] == ["a"]
    assert snapshot(repo, db) == before


def test_a_normal_phase_has_no_field_and_y_alone_merges(tmp_path):
    db = tmp_path / "source.db"
    repo = build(tmp_path, db)
    state = tmp_path / "state"
    placed = place(db, state)

    async def scenario() -> tuple[int, str]:
        app = make_app(state)
        async with app.run_test(size=(120, 40)) as pilot:
            await settle(app, pilot)
            await pilot.press("m")
            await until(pilot, lambda: is_dialog(app))
            fields = len(app.screen.query("Input"))
            command = dialog_text(app, "#dialog-command")
            await pilot.press("y")
            await finished(app, pilot)
            return fields, command

    fields, command = run(scenario)
    assert fields == 0
    assert "--user-ok" not in command
    assert snapshot(repo, placed)["status"] == "MERGED"


# ── abandon ───────────────────────────────────────────────────────────────────────────────────


def abandon_world(tmp_path: Path) -> tuple[Path, Path]:
    db = tmp_path / "source.db"
    build(tmp_path, db, stage="open")
    state = tmp_path / "state"
    return place(db, state), state


def status_of(db: Path) -> str:
    con = core.open_db(db)
    try:
        return core.phase_status(con, "a")
    finally:
        con.close()


def test_abandon_confirmed_with_y_after_a_reason(tmp_path):
    placed, state = abandon_world(tmp_path)

    async def scenario() -> str:
        app = make_app(state)
        async with app.run_test(size=(120, 40)) as pilot:
            await settle(app, pilot)
            await pilot.press("a")
            await until(pilot, lambda: is_dialog(app))
            await pilot.press(*"motivo")
            await pilot.press("enter")
            await pilot.press("y")
            await finished(app, pilot)
            return pane(app)

    text = run(scenario)
    assert status_of(placed) == "DROPPED", text


def test_typing_y_in_the_reason_does_not_confirm_an_abandon(tmp_path):
    placed, state = abandon_world(tmp_path)

    async def scenario() -> bool:
        app = make_app(state)
        async with app.run_test(size=(120, 40)) as pilot:
            await settle(app, pilot)
            await pilot.press("a")
            await until(pilot, lambda: is_dialog(app))
            await pilot.press(*"yes")  # typed into the field, not a confirmation
            await pilot.pause()
            still_open = is_dialog(app)
            await pilot.press("escape")
            await finished(app, pilot)
            return still_open

    assert run(scenario) is True
    assert status_of(placed) == "OPEN"


def test_abandon_needs_a_reason(tmp_path):
    placed, state = abandon_world(tmp_path)

    async def scenario() -> tuple[bool, str]:
        app = make_app(state)
        async with app.run_test(size=(120, 40)) as pilot:
            await settle(app, pilot)
            await pilot.press("a")
            await until(pilot, lambda: is_dialog(app))
            await pilot.press("enter")
            await pilot.pause()
            error = dialog_text(app, "#dialog-error")
            still_open = is_dialog(app)
            await pilot.press("escape")
            await finished(app, pilot)
            return still_open, error

    still_open, error = run(scenario)
    assert still_open is True
    assert error == "the reason is required"
    assert status_of(placed) == "OPEN"


def test_abandon_cancelled_writes_nothing(tmp_path):
    placed, state = abandon_world(tmp_path)

    async def scenario() -> None:
        app = make_app(state)
        async with app.run_test(size=(120, 40)) as pilot:
            await settle(app, pilot)
            await pilot.press("a")
            await until(pilot, lambda: is_dialog(app))
            await pilot.press(*"motivo")
            await pilot.press("enter")
            await pilot.press("n")
            await finished(app, pilot)

    run(scenario)
    assert status_of(placed) == "OPEN"


def test_abandon_refuses_without_a_terminal_at_action_time(tmp_path, monkeypatch):
    placed, state = abandon_world(tmp_path)
    monkeypatch.setattr(owner, "interactive_terminal", lambda: False)

    async def scenario() -> str:
        app = make_app(state)
        async with app.run_test(size=(120, 40)) as pilot:
            await settle(app, pilot)
            await pilot.press("a")
            await until(pilot, lambda: is_dialog(app))
            await pilot.press(*"motivo")
            await pilot.press("enter")
            await pilot.press("y")
            await finished(app, pilot)
            return pane(app)

    assert owner.terminal_refusal("BIFROST_ERROR") in run(scenario)
    assert status_of(placed) == "OPEN"


# ── fallback routing and the command lines they build ─────────────────────────────────────────


def test_route_runs_in_process_when_it_can_and_falls_back_in_order():
    assert actions.route(in_process=True, environ={"TMUX": "/tmp/x"}) == "inprocess"
    assert actions.route(in_process=False, environ={"TMUX": "/tmp/x"}) == "tmux_popup"
    assert actions.route(in_process=False, environ={}) == "suspend"
    assert actions.route(in_process=False, environ={"TMUX": ""}) == "suspend"


def test_popup_runs_the_cli_line_it_is_given(tmp_path):
    line = actions._cli_line(tmp_path / "s.db", tmp_path / "my repo", "merge", "a")  # pyright: ignore[reportPrivateUsage]
    argv = actions.popup_argv(line)
    assert argv[:4] == ["tmux", "display-popup", "-E", line]
    expected = ["bifrost", "--repo", str(tmp_path / "my repo"), "--db", str(tmp_path / "s.db")]
    assert shlex.split(argv[3]) == [*expected, "merge", "a"]


def test_command_lines_parse_with_the_cli_parser(tmp_path):
    repo, db = tmp_path / "r", tmp_path / "s.db"
    review = {"id": 3, "head_sha": "abcdef0123"}
    merge_line = actions.merge_preview(db, repo, "a", "t", "integ", review).command
    args = cli.build_parser().parse_args(shlex.split(merge_line)[1:])
    assert (args.command, args.phase) == ("merge", "a")
    abandon_line = actions.abandon_preview(db, repo, "a", "motivo com espaço").command
    args = cli.build_parser().parse_args(shlex.split(abandon_line)[1:])
    assert (args.command, args.phase, args.reason) == ("abandon", "a", "motivo com espaço")
