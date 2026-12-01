"""Widgets this app adjusts. Today one: the table every tab draws its rows in."""

from collections.abc import Iterable

from rich.text import Text
from textual.widgets import DataTable
from textual.widgets.data_table import RowKey


class Table(DataTable[Text]):
    """A DataTable whose header never keeps the widths of an earlier content.

    Textual (8.2.8, and its main branch as of 2026-12-01) measures the columns on the table's Idle,
    after `add_row` returned, and changes their widths without dropping what it had drawn. A
    repaint that lands between the two caches the header at the old widths, and that header stays
    until something else invalidates it (focus, a resize, the next fill): the rows are drawn at the
    new widths under a header at the old ones. Here a width that changed drops the drawn lines.

    `_update_dimensions` and `_clear_caches` are private to Textual: read this again on an upgrade,
    and delete the class once Textual invalidates on its own. `tests/test_tui_widgets.py` fails
    when the fix stops holding.
    """

    _measured: tuple[int, ...] = ()

    def _update_dimensions(self, new_rows: Iterable[RowKey]) -> None:
        super()._update_dimensions(new_rows)
        widths = (
            self._label_column.content_width,
            *(column.content_width for column in self.columns.values()),
        )
        if widths != self._measured:
            self._measured = widths
            self._clear_caches()
            self.refresh()
