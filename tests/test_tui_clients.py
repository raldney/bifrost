"""The MCP clients on the Agents tab: what is read about each one, and the connect and disconnect
keys. The clients themselves are a fake command line (`Clients`): no real one runs.
Skipped without the `tui` extra."""

import asyncio
from collections.abc import Callable, Coroutine, Sequence
from pathlib import Path
from typing import Any

import pytest

pytest.importorskip("textual")

from textual.widgets import DataTable, Input, Static, TabbedContent

from bifrost import connect
from bifrost.errors import BifrostError
from bifrost.tui import clients, dialogs, themes
from bifrost.tui.app import BifrostApp
from bifrost.tui.clients_tab import CHECKING, KEYS
from bifrost.tui.themes import NORDIC
from tests.conftest import git, settle_workers

Notice = tuple[str, str]


class Clients:
    """A machine with some clients installed, and what each one has registered: the repository
    and the agent, as `mcp get` and `mcp list` would print them."""

    def __init__(self, *installed: str) -> None:
        self.installed = set(installed)
        self.saved: dict[str, tuple[str, str]] = {}
        self.calls: list[list[str]] = []
        self.fail_add = False

    def lookup(self, name: str) -> str | None:
        return f"/bin/{name}" if name in self.installed else None

    def runner(self, cmd: Sequence[str], cwd: Path | None = None) -> tuple[int, str]:
        self.calls.append(list(cmd))
        client, verb = cmd[0], cmd[2]
        if verb == "get":
            if client not in self.saved:
                return 1, "No MCP server named 'bifrost' found."
            repo, agent = self.saved[client]
            return 0, f"bifrost\n  env: BIFROST_REPO={repo} BIFROST_AGENT={agent}"
        if verb == "list":
            return 0, "bifrost: connected" if client in self.saved else "no servers"
        if verb == "remove":
            return (0, "removed") if self.saved.pop(client, None) else (1, "not found")
        if self.fail_add:
            return 1, "the client refused"
        env = dict(part.split("=", 1) for part in cmd if part.startswith("BIFROST_"))
        self.saved[client] = (env["BIFROST_REPO"], env["BIFROST_AGENT"])
        return 0, "added"


def by_client(rows: tuple[clients.ClientRow, ...]) -> dict[str, clients.ClientRow]:
    return {row.client: row for row in rows}


# ── what is read ─────────────────────────────────────────────────────────────────────────────


def test_every_known_client_is_listed_and_only_the_installed_ones_are_asked(tmp_path: Path):
    machine = Clients("claude", "codex")
    rows = clients.read(tmp_path, runner=machine.runner, lookup=machine.lookup)
    assert [row.client for row in rows] == list(connect.CLIENTS)
    assert {row.client: row.state for row in rows} == {
        "claude": "not connected",
        "agy": "not installed",
        "gemini": "not installed",
        "codex": "not connected",
        "opencode": "not installed",
    }
    assert sorted(call[0] for call in machine.calls) == ["claude", "codex"]


def test_a_registration_counts_only_for_this_repository_and_shows_its_agent(tmp_path: Path):
    machine = Clients("claude", "codex", "gemini")
    machine.saved = {
        "claude": (str(tmp_path), "claude-7"),
        "codex": ("/some/other/repo", "codex-2"),
        "gemini": ("/unknown", "gemini-1"),
    }
    rows = by_client(clients.read(tmp_path, runner=machine.runner, lookup=machine.lookup))
    assert (rows["claude"].state, rows["claude"].detail) == ("connected", "as claude-7")
    assert rows["claude"].agent == "claude-7"  # what the connect dialog proposes again
    assert (rows["codex"].state, rows["codex"].detail) == (
        "not connected",
        "registered for another repository",
    )
    # Gemini only lists its servers: connected, and the row says what cannot be told
    assert rows["gemini"].state == "connected"
    assert "does not show for which repository" in rows["gemini"].detail


def test_the_runner_survives_a_missing_and_a_hanging_client(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    assert clients.quiet_runner(["bifrost-no-such-client", "mcp", "list"])[0] == 1
    monkeypatch.setattr(clients, "CHECK_TIMEOUT_S", 0.2)
    code, said = clients.quiet_runner(["sleep", "5"])
    assert code == 1 and "did not answer" in said
    assert clients.quiet_runner(["cat"]) == (0, "")  # no stdin to wait on


@pytest.mark.parametrize("text", ["", "  ", "two words", "-x", "a/b"])
def test_a_bad_agent_id_is_refused(text: str):
    assert clients.agent_error(text) is not None


def test_a_usual_agent_id_is_accepted():
    assert clients.agent_error(" claude-2 ") is None


def test_connect_and_disconnect_say_what_happened_or_raise(tmp_path: Path):
    machine = Clients("codex")
    kw: dict[str, Any] = {"runner": machine.runner, "lookup": machine.lookup}
    done = clients.connect_client(tmp_path, "codex", "codex-3", **kw)
    assert done.message == f"codex connected to {tmp_path.name} as codex-3"
    assert machine.saved["codex"] == (str(tmp_path), "codex-3")
    assert clients.disconnect_client(tmp_path, "codex", **kw).message == "codex disconnected"
    assert "no registration" in clients.disconnect_client(tmp_path, "codex", **kw).message
    machine.fail_add = True
    with pytest.raises(BifrostError, match="the client refused"):
        clients.connect_client(tmp_path, "codex", "codex-3", **kw)
    with pytest.raises(BifrostError, match="not installed"):
        clients.connect_client(tmp_path, "gemini", "gemini-1", **kw)


def test_the_preview_names_the_cli_command_and_warns_about_one_registration_per_machine(
    tmp_path: Path,
):
    local = clients.connect_preview(tmp_path, "claude", "claude-1")
    assert local.command == f"bifrost --repo {tmp_path} connect --client claude --agent claude-1"
    assert "whole machine" not in local.effect
    assert "whole machine" in clients.connect_preview(tmp_path, "gemini", "gemini-1").effect
    gone = clients.disconnect_preview(tmp_path, "codex")
    assert gone.command == f"bifrost --repo {tmp_path} disconnect --client codex"


# ── in the app ───────────────────────────────────────────────────────────────────────────────


def run(scenario: Callable[[], Coroutine[Any, Any, Any]]) -> Any:
    return asyncio.run(scenario())


def make_app(tmp_path: Path, machine: Clients, project: str = "alpha") -> BifrostApp:
    app = BifrostApp(
        state_root=tmp_path / "state",
        registry=tmp_path / "projects.toml",
        appearance=themes.Appearance(theme=NORDIC, ascii_only=False, forced=False),
        project=project,
        poll_interval=60.0,
    )
    app._client_runner = machine.runner  # pyright: ignore[reportPrivateUsage]
    app._client_lookup = machine.lookup  # pyright: ignore[reportPrivateUsage]
    return app


async def open_agents(app: BifrostApp, pilot: Any) -> None:
    await settle_workers(app, pilot)
    app.query_one(TabbedContent).active = "agents"
    await settle_workers(app, pilot)
    app.query_one("#clients-table", DataTable).focus()
    await pilot.pause()


def rows(app: BifrostApp) -> list[list[str]]:
    table = app.query_one("#clients-table", DataTable)
    return [[str(cell.plain) for cell in table.get_row(row.key)] for row in table.ordered_rows]


def text(app: BifrostApp, selector: str) -> str:
    return str(app.query_one(selector, Static).content)


def test_the_agents_tab_lists_the_clients_once_it_is_opened(world: dict[str, Path]):
    machine = Clients("claude", "gemini")
    machine.saved["claude"] = (str(world["repo"]), "claude-1")

    async def scenario() -> tuple[int, list[list[str]], str]:
        app = make_app(world["alpha"].parents[2], machine)
        async with app.run_test(size=(120, 30)) as pilot:
            await settle_workers(app, pilot)
            before = len(machine.calls)  # nothing is asked until the tab is shown
            await open_agents(app, pilot)
            return before, rows(app), text(app, "#clients-state")

    before, shown, state = run(scenario)

    assert before == 0
    assert shown[0] == ["claude · Claude Code", "✓ connected", "as claude-1"]
    assert shown[2][:2] == ["gemini · Gemini CLI", "○ not connected"]
    assert shown[3] == ["codex · Codex (GPT)", "· not installed", "-"]
    assert state == KEYS


def test_o_connects_the_client_under_the_cursor_after_the_dialog(
    world: dict[str, Path], notices: list[Notice]
):
    machine = Clients("claude", "codex")

    async def scenario() -> tuple[str, str, list[list[str]]]:
        app = make_app(world["alpha"].parents[2], machine)
        async with app.run_test(size=(120, 30)) as pilot:
            await open_agents(app, pilot)
            await pilot.press("o")
            await pilot.pause()
            assert isinstance(app.screen, dialogs.ConfirmScreen)
            proposed = app.screen.query_one(Input).value
            command = str(app.screen.query_one("#dialog-command", Static).content)
            await pilot.press("enter")
            await settle_workers(app, pilot)
            return proposed, command, rows(app)

    proposed, command, shown = run(scenario)

    repo = world["repo"]
    assert proposed == "claude-1"
    assert f"bifrost --repo {repo} connect --client claude --agent claude-1" in command
    assert machine.saved["claude"] == (str(repo), "claude-1")
    assert shown[0][1:] == ["✓ connected", "as claude-1"]  # asked again after the change
    assert ("information", f"claude connected to {repo.name} as claude-1") in notices


def test_x_disconnects_and_a_cancelled_dialog_changes_nothing(
    world: dict[str, Path], notices: list[Notice]
):
    machine = Clients("claude")
    machine.saved["claude"] = (str(world["repo"]), "claude-1")

    async def scenario() -> tuple[bool, list[str]]:
        app = make_app(world["alpha"].parents[2], machine)
        async with app.run_test(size=(120, 30)) as pilot:
            await open_agents(app, pilot)
            await pilot.press("x")
            await pilot.pause()
            await pilot.press("escape")
            await settle_workers(app, pilot)
            kept = "claude" in machine.saved
            await pilot.press("x")
            await pilot.pause()
            await pilot.press("enter")
            await settle_workers(app, pilot)
            return kept, rows(app)[0]

    kept, row = run(scenario)

    assert kept
    assert "claude" not in machine.saved
    assert row[1] == "○ not connected"
    assert ("information", "claude disconnected") in notices


def test_the_keys_are_hidden_when_they_cannot_run(world: dict[str, Path]):
    machine = Clients("claude")

    async def scenario() -> tuple[bool | None, bool | None]:
        app = make_app(world["alpha"].parents[2], machine)
        async with app.run_test(size=(120, 30)) as pilot:
            await settle_workers(app, pilot)
            on_queue = app.check_action("connect", ())
            await pilot.press("o")  # on the queue tab
            await open_agents(app, pilot)
            await pilot.press("down")  # agy: not installed
            await pilot.pause()
            not_installed = app.check_action("connect", ())
            await pilot.press("o")
            await pilot.pause()
            assert not isinstance(app.screen, dialogs.ConfirmScreen)
            return on_queue, not_installed

    assert run(scenario) == (False, False)
    assert machine.saved == {}


def test_a_failed_connect_is_reported_and_the_keys_work_again(
    world: dict[str, Path], notices: list[Notice]
):
    machine = Clients("claude")
    machine.fail_add = True

    async def scenario() -> bool:
        app = make_app(world["alpha"].parents[2], machine)
        async with app.run_test(size=(120, 30)) as pilot:
            await open_agents(app, pilot)
            await pilot.press("o")
            await pilot.pause()
            await pilot.press("enter")
            await settle_workers(app, pilot)
            await pilot.press("o")  # not "a change is already running"
            await pilot.pause()
            return isinstance(app.screen, dialogs.ConfirmScreen)

    assert run(scenario)
    assert ("error", "connect claude failed: claude: the client refused") in notices


def test_r_asks_the_clients_again_and_another_project_gets_its_own_answer(
    world: dict[str, Path],
):
    machine = Clients("claude")

    async def scenario() -> tuple[str, str, str]:
        app = make_app(world["alpha"].parents[2], machine)
        async with app.run_test(size=(120, 30)) as pilot:
            await open_agents(app, pilot)
            first = rows(app)[0][1]
            machine.saved["claude"] = (str(world["repo"]), "claude-1")  # connected from a terminal
            await pilot.press("r")
            await settle_workers(app, pilot)
            again = rows(app)[0][1]
            app._select("beta-5e6f7a8b")  # pyright: ignore[reportPrivateUsage]
            await settle_workers(app, pilot)
            return first, again, text(app, "#clients-state")

    first, again, beta_state = run(scenario)

    assert (first, again) == ("○ not connected", "✓ connected")
    assert beta_state.startswith("repository path is unknown")  # beta: no repository, no rows


def test_the_checking_message_shows_while_the_clients_are_asked(world: dict[str, Path]):
    machine = Clients("claude")

    async def scenario() -> str:
        app = make_app(world["alpha"].parents[2], machine)
        async with app.run_test(size=(120, 30)) as pilot:
            await settle_workers(app, pilot)
            app._clients_loading = True  # pyright: ignore[reportPrivateUsage]
            app._render_clients()  # pyright: ignore[reportPrivateUsage]
            return text(app, "#clients-state")

    assert run(scenario) == CHECKING


def test_the_help_screen_lists_the_two_keys_with_their_tab(world: dict[str, Path]):
    app = make_app(world["alpha"].parents[2], Clients())
    listed = {(key, action, tabs) for key, action, tabs in app.help_rows()}
    assert ("o", "connect a client", "agents") in listed
    assert ("x", "disconnect a client", "agents") in listed
    assert ("r", "reload", "docs, brain, dash, agents, live") in listed


# ── N: a project from a task ─────────────────────────────────────────────────────────────────


def test_n_creates_a_project_from_the_task_and_selects_it(
    tmp_path: Path, repo: Path, notices: list[Notice], monkeypatch: pytest.MonkeyPatch
):
    from textual.widgets import OptionList, TextArea

    from bifrost.tui.new_project_modal import NewProjectScreen

    monkeypatch.chdir(repo)  # the TUI is opened in the target directory
    (tmp_path / "state").mkdir()

    async def scenario() -> tuple[list[str], str, str, list[list[str]], str | None]:
        app = make_app(tmp_path, Clients(), project="")
        async with app.run_test(size=(120, 40)) as pilot:
            await settle_workers(app, pilot)
            options = app.query_one("#projects", OptionList)
            empty = [
                str(options.get_option_at_index(i).prompt) for i in range(options.option_count)
            ]
            await pilot.press("N")
            await pilot.pause()
            assert isinstance(app.screen, NewProjectScreen)
            directory = app.screen.query_one("#project-directory", Input).value
            await pilot.press("ctrl+s")  # no title yet
            await pilot.pause()
            error = str(app.screen.query_one("#project-error", Static).content)
            app.screen.query_one("#project-title", Input).value = "Login page"
            app.screen.query_one("#project-task", TextArea).text = "Build the login page."
            await pilot.pause()
            await pilot.press("ctrl+s")
            await settle_workers(app, pilot)
            table = app.query_one("#queue-table", DataTable)
            queue = [[str(c.plain) for c in table.get_row(r.key)] for r in table.ordered_rows]
            return empty, directory, error, queue, app.selected.name if app.selected else None

    empty, directory, error, queue, selected = run(scenario)

    assert empty == ["no projects on this machine", "N: new project from a task"]
    assert directory == str(repo)
    assert error == "the title is required"
    assert selected == repo.name
    assert ["projeto-1", "Login page"] in [row[:2] for row in queue]
    assert ("information", f"project {repo.name}: unit projeto-1 is in the queue") in notices
    assert (repo / "docs" / "plans" / "units" / "ut-1.md").is_file()


def test_n_cancelled_writes_nothing_and_a_failure_is_reported(
    tmp_path: Path, repo: Path, notices: list[Notice], monkeypatch: pytest.MonkeyPatch
):
    from textual.widgets import TextArea

    monkeypatch.chdir(repo)
    (tmp_path / "state").mkdir()
    git(repo, "checkout", "-q", "--detach")  # no branch to take as the integration branch

    async def scenario() -> bool:
        app = make_app(tmp_path, Clients(), project="")
        async with app.run_test(size=(120, 40)) as pilot:
            await settle_workers(app, pilot)
            await pilot.press("N")
            await pilot.pause()
            await pilot.press("escape")
            await pilot.pause()
            untouched = not (repo / ".bifrost").exists()
            await pilot.press("N")
            await pilot.pause()
            app.screen.query_one("#project-title", Input).value = "T"
            app.screen.query_one("#project-task", TextArea).text = "x"
            await pilot.press("ctrl+s")
            await settle_workers(app, pilot)
            await pilot.press("N")  # the key works again after the failure
            await pilot.pause()
            return untouched and len(app.screen_stack) == 2

    assert run(scenario)
    assert any(
        severity == "error"
        and message.startswith("new project failed:")
        and "--base-branch" in message
        for severity, message in notices
    )
