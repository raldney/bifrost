"""The MCP clients, on the Agents tab: under the sessions connected now, each client bifrost
knows and whether it is registered for the selected project's repository."""

from rich.text import Text
from textual.widgets import Static

from bifrost.tui import clients, themes
from bifrost.tui.actions import REPO_UNKNOWN
from bifrost.tui.tables import TablesMixin

CHECKING = "asking each client..."
KEYS = "o connect   x disconnect   r check again"
# The glyph of each state is a status glyph that already means the same thing in the queue.
_GLYPH = {
    clients.CONNECTED: "merged",
    clients.NOT_CONNECTED: "ready",
    clients.NOT_INSTALLED: "dropped",
}


class ClientsMixin(TablesMixin):
    def _reset_clients(self) -> None:
        """A new project: its clients are asked again, at once when the Agents tab is shown."""
        self._clients = None
        self._clients_loading = False
        self._clients_seq += 1
        self._render_clients()
        if self._active_tab() == "agents":
            self._load_clients()

    def _load_clients(self) -> None:
        project = self.selected
        if project is None or project.repo is None:
            self._render_clients()
            return
        repo = project.repo
        self._clients_seq += 1
        seq = self._clients_seq
        self._clients_loading = True
        self._render_clients()

        def work() -> None:
            rows = clients.read(repo, runner=self._client_runner, lookup=self._client_lookup)
            self._post(self._apply_clients, seq, rows)

        self.run_worker(work, thread=True, group="clients", exit_on_error=False)

    def _apply_clients(self, seq: int, rows: tuple[clients.ClientRow, ...]) -> None:
        if seq != self._clients_seq:  # another project, or a newer check, is on its way
            return
        self._clients = rows
        self._clients_loading = False
        self._render_clients()

    def _clients_message(self) -> str:
        project = self.selected
        if project is None:
            return ""
        if project.repo is None:
            return REPO_UNKNOWN
        if self._clients_loading:
            return CHECKING
        return KEYS if self._clients is not None else ""

    def _render_clients(self) -> None:
        self.query_one("#clients-state", Static).update(Text(self._clients_message()))
        table = self._table("#clients-table")
        ascii_only = self._appearance.ascii_only
        with self._cursor_kept(table):
            table.clear()
            for row in self._clients or ():
                glyph = themes.status_glyph(_GLYPH[row.state], ascii_only=ascii_only)
                table.add_row(
                    Text(row.label),
                    Text(f"{glyph} {row.state}"),
                    Text(row.detail or "-"),
                    key=row.client,
                )
        self._refresh_footer()

    def _client_under_cursor(self) -> clients.ClientRow | None:
        table = self._table("#clients-table")
        if self._clients is None or not 0 <= table.cursor_row < table.row_count:
            return None
        key = table.ordered_rows[table.cursor_row].key.value
        return next((row for row in self._clients if row.client == key), None)
