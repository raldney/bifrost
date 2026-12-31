"""The six tables read from the state database, and the one place that decides a tab's message."""

from rich.style import Style
from rich.text import Text
from textual.widgets import DataTable

from bifrost import overview
from bifrost.tui import actions, themes
from bifrost.tui import format as fmt
from bifrost.tui.actions import REPO_UNKNOWN
from bifrost.tui.base import AppBase

TABLE_IDS = (
    "queue-table",
    "pending-table",
    "verdicts-table",
    "agents-table",
    "memory-table",
    "events-table",
)
DATABASE_KEYS = frozenset({"queue", "pending", "verdicts", "agents", "events"})
NOT_INITIALIZED = (
    "not initialized: no state database yet (run `bifrost init`, then `bifrost plan sync`)"
)
_EMPTY = {
    "queue": "no phases yet: run `bifrost plan sync`",
    "pending": "no reviews waiting",
    "verdicts": "no verdicts yet",
    "agents": "no agents connected",
    "memory": 'no durable facts yet (`bifrost remember "..."`)',
    "events": "no events yet",
}
_QUEUE_TITLE_WIDTH = 32
_MEMORY_TEXT_WIDTH = 60
# A queue group's header is a row whose key starts with a NUL: no phase id can start with one.
GROUP_KEY_PREFIX = "\x00group:"
_HEADER_STYLE = Style(bold=True)  # the words carry the header; no color is needed


def group_key(key: str) -> str:
    return GROUP_KEY_PREFIX + key


def is_header(row_key: str) -> bool:
    return row_key.startswith(GROUP_KEY_PREFIX)


def _agent_cell(item: overview.QueueItem, *, ascii_only: bool) -> str:
    """Queue AGENT column: active holder (plus co-owner hint when multi-agent), or the planned
    `implementers -> reviewers` assignment when unassigned, or `-`."""
    arrow = "->" if ascii_only else "→"
    if item.agent:
        if len(item.implementers) > 1:
            return f"{item.agent} (+{len(item.implementers) - 1})"
        return item.agent
    if item.implementers or item.reviewers:
        impl = "+".join(item.implementers) if item.implementers else "*"
        if item.reviewers:
            return f"{impl} {arrow} {'+'.join(item.reviewers)}"
        return impl
    return "-"


class TablesMixin(AppBase):
    def _setup_tables(self) -> None:
        self._table("#queue-table").add_columns("ID", "PHASE", "LANE", "STATUS", "AGENT")
        self._table("#pending-table").add_columns("REVIEW", "PHASE", "TITLE", "BY", "CRIT")
        self._setup_verdict_columns()
        self._table("#agents-table").add_columns("AGENT", "CLIENT", "AGE", "HOLDS")
        self._table("#clients-table").add_columns("CLIENT", "BIFROST", "DETAIL")
        self._table("#memory-table").add_columns("TAG", "FACT", "ID")
        self._table("#events-table").add_columns("TIME", "AGENT", "KIND", "REF")
        self._table("#brain-table").add_columns("KIND", "TITLE")
        self._table("#dash-fronts-table").add_columns(
            "FRONT", "PROGRESS", "LEFT", "WIP", "BLK", "OPEN"
        )
        self._table("#dash-attn-table").add_columns("KIND", "ID", "DETAIL")
        self._table("#dash-stats-table").add_columns("AGENT", "ON", "MRG", "RET/P", "BLK")
        self._table("#dash-projects-table").add_columns(
            "PROJECT", "PROGRESS", "PEND", "APPR", "BLK", "ON", "EVENT"
        )
        self._table("#live-wt-table").add_columns(
            "PHASE", "AGENT", "STATUS", "COMMITS", "DIRTY", "DIFF"
        )
        self._docs_tree().show_root = False

    def _setup_verdict_columns(self) -> None:
        """Below 80 columns the MINOR count goes: the verdict table must fit the 60-column floor."""
        table = self._table("#verdicts-table")
        table.clear(columns=True)
        table.add_columns("REVIEW", "PHASE", "VERDICT", "AUTHOR", "REVIEWER", "BLOCKER", "MAJOR")
        if self._wide:
            table.add_column("MINOR")

    def _clear_tables(self) -> None:
        for table_id in TABLE_IDS:
            self._table(f"#{table_id}").clear()

    def _render_queue(self) -> None:
        """The queue in groups of next action: a header row per group, then its phases. A hidden
        group (merged, dropped) shows its header with the count and no phases until `h`."""
        table = self._table("#queue-table")
        ascii_only = self._appearance.ascii_only
        groups = fmt.filter_groups(
            fmt.order_queue(self._data.queue, self._data.queue_facts), self._filter
        )
        shown = 0
        fresh = table.row_count == 0  # the first rows of a project: the cursor starts on a phase
        with self._cursor_kept(table):
            table.clear()
            for group in groups:
                header = fmt.group_header(
                    themes.group_label(self.theme, group.key),
                    len(group.items),
                    hidden=group.hidden,
                    show_hidden=self._show_history,
                    wide=self._wide,
                    ascii_only=ascii_only,
                )
                table.add_row(
                    Text(header, style=_HEADER_STYLE),
                    Text(""),
                    Text(""),
                    Text(""),
                    Text(""),
                    key=group_key(group.key),
                )
                if group.hidden and not self._show_history:
                    continue
                for item in group.items:
                    shown += 1
                    status = themes.status_cell(
                        themes.phase_status_key(item.status),
                        wide=self._wide,
                        ascii_only=ascii_only,
                    )
                    if item.status == "PR_OPEN":
                        tag = fmt.pr_label(item.pr_url)
                        if tag:
                            status = f"{status} {tag}"
                    title = item.title
                    if item.stacked_on and item.status not in ("MERGED", "DROPPED"):
                        arrow = "<-" if ascii_only else "↳"
                        title = f"{title} {arrow} {item.stacked_on}"
                    agent_cell = _agent_cell(item, ascii_only=ascii_only)
                    table.add_row(
                        Text(item.id),
                        Text(fmt.clip(title, _QUEUE_TITLE_WIDTH, ascii_only=ascii_only)),
                        Text(item.lane or "-"),
                        Text(status),
                        Text(agent_cell),
                        key=item.id,
                    )
        if fresh and shown:
            self._start_on_first_phase(table)
        hint = None
        if self._data.queue and not shown:
            hint = self._nothing_shown_hint()
        self._settle("queue", rows=shown, hint=hint)
        self._refresh_footer()

    def _start_on_first_phase(self, table: DataTable[Text]) -> None:
        for index, row in enumerate(table.ordered_rows):
            if not is_header(str(row.key.value)):
                table.move_cursor(row=index)
                return

    def _nothing_shown_hint(self) -> str:
        if fmt.filter_queue(self._data.queue, self._filter):
            return "only merged, dropped or abandoned phases match: h shows them"
        return f"no phase matches {self._filter.strip()!r}; esc clears"

    def _render_pending(self, rows: tuple[overview.PendingReview, ...]) -> None:
        table = self._table("#pending-table")
        ascii_only = self._appearance.ascii_only
        with self._cursor_kept(table):
            table.clear()
            for review in rows:
                table.add_row(
                    Text(str(review.review)),
                    Text(review.phase),
                    Text(fmt.clip(review.title, _QUEUE_TITLE_WIDTH, ascii_only=ascii_only)),
                    Text(review.implemented_by),
                    Text(review.criticality),
                    key=f"p{review.review}",
                )
        self._settle("pending", rows=len(rows))
        self._refresh_footer()

    def _render_verdicts(self, rows: tuple[overview.Verdict, ...]) -> None:
        table = self._table("#verdicts-table")
        ascii_only = self._appearance.ascii_only
        dimmed = Style(dim=True)  # no literal color: the words also say "(superseded)"
        with self._cursor_kept(table):
            table.clear()
            for verdict in rows:
                counts = fmt.count_findings(verdict.findings)
                status = themes.verdict_cell(
                    verdict.verdict,
                    superseded=verdict.superseded,
                    wide=self._wide,
                    ascii_only=ascii_only,
                )
                cells = (
                    str(verdict.review),
                    verdict.phase,
                    status,
                    verdict.implemented_by,
                    verdict.reviewer or "-",
                    *(str(counts[s]) for s in self._severities_shown()),
                )
                style = dimmed if verdict.superseded else Style.null()
                table.add_row(
                    *(Text(cell, style=style) for cell in cells), key=f"v{verdict.review}"
                )
        self._settle("verdicts", rows=len(rows))
        self._refresh_footer()

    def _severities_shown(self) -> tuple[str, ...]:
        return fmt.SEVERITIES if self._wide else fmt.SEVERITIES[:-1]

    def _render_agents(
        self, agents: tuple[overview.AgentSession, ...], queue: tuple[overview.QueueItem, ...]
    ) -> None:
        table = self._table("#agents-table")
        now = self._clock()
        with self._cursor_kept(table):
            table.clear()
            for agent in agents:
                table.add_row(
                    Text(agent.agent),
                    Text(agent.client or "-"),
                    Text(fmt.humanize_age(now - agent.last_seen)),
                    Text(fmt.held_phase(agent.agent, queue) or "-"),
                    key=agent.session,
                )
        self._settle("agents", rows=len(agents))
        self._show_watch()

    def _render_memory(self, facts: tuple[overview.MemoryFact, ...]) -> None:
        table = self._table("#memory-table")
        ascii_only = self._appearance.ascii_only
        with self._cursor_kept(table):
            table.clear()
            for fact in facts:
                table.add_row(
                    Text(fact.tag or "general"),
                    Text(fmt.clip(fact.text, _MEMORY_TEXT_WIDTH, ascii_only=ascii_only)),
                    Text(fact.id),
                    key=fact.id,
                )
        repo_known = self.selected is None or self.selected.repo is not None
        self._settle("memory", rows=len(facts), hint=None if repo_known else REPO_UNKNOWN)

    def _render_events(self, events: tuple[overview.Event, ...]) -> None:
        table = self._table("#events-table")
        with self._cursor_kept(table, follow_tail=True):
            table.clear()
            for event in events:
                table.add_row(
                    Text(fmt.clock(event.ts)),
                    Text(event.agent or "-"),
                    Text(event.kind),
                    Text(event.ref or "-"),
                    key=str(event.id),
                )
        self._settle("events", rows=len(events))
        self._render_strip(self.size.width)

    def _settle(self, key: str, *, rows: int, hint: str | None = None) -> None:
        """The one place that decides a tab's message: no project, not initialized, an error,
        nothing when there are rows, the hint for this tab, then the empty text."""
        if key == "queue":
            self._queue_empty = (
                rows == 0
                and hint is None
                and self.selected is not None
                and self.selected.has_db
                and "queue" not in self._data.errors
            )
            self._sync_art(self.size.width, self.size.height)
        if self.selected is None:
            self._set_state(key, self._no_selection_text())
        elif key in DATABASE_KEYS and not self.selected.has_db:
            self._set_state(key, NOT_INITIALIZED)
        elif key in self._data.errors:
            self._set_state(key, f"error: {self._data.errors[key]}", error=True)
        elif rows:
            self._set_state(key, None)
        else:
            self._set_state(key, hint or _EMPTY[key])

    def _phase_under_cursor(self, empty_reason: str) -> str | None:
        """The phase id of the highlighted queue row. Refused with a reason when the queue has no
        row (`empty_reason`) or when the row is a group header."""
        table = self._table("#queue-table")
        if not 0 <= table.cursor_row < table.row_count:
            self._refuse(empty_reason)
            return None
        key = str(table.ordered_rows[table.cursor_row].key.value)
        if is_header(key):
            self._refuse(actions.GROUP_HEADER)
            return None
        return key

    def _cursor_cells(self, selector: str) -> list[str] | None:
        """The highlighted row of a table as text cells, or None when the table has no row."""
        table = self._table(selector)
        if not 0 <= table.cursor_row < table.row_count:
            return None
        row = table.ordered_rows[table.cursor_row]
        return [str(cell.plain) for cell in table.get_row(row.key)]
