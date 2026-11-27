"""The Bifröst bar: one line under the header, drawn only in `nordic`. The cells and the labels come
from `norse`; this widget only colors them with the theme variables and runs the one shimmer.

The shimmer is a timer that exists for its own length (SWEEP_STEPS frames, about 600 ms) and is then
stopped. Nothing runs while the bar is still.
"""

from rich.text import Text
from textual.timer import Timer
from textual.widget import Widget

from bifrost.tui import norse

SWEEP_INTERVAL_S = 0.1


class Bridge(Widget):
    def __init__(self, *, id: str, ascii_only: bool) -> None:
        super().__init__(id=id)
        self._ascii_only = ascii_only
        self._merged = 0
        self._total = 0
        self._active = False
        self.palette: dict[str, str] = {}  # the theme variables that color the cells
        self._frame: int | None = None
        self._timer: Timer | None = None
        self.flashes = 0  # shimmers started: the test seam for the flash rule

    @property
    def sweeping(self) -> bool:
        return self._timer is not None

    def set_progress(
        self, merged: int, total: int, *, active: bool, palette: dict[str, str]
    ) -> None:
        self._merged = merged
        self._total = total
        self._active = active
        self.palette = palette
        self.refresh()

    def sweep(self) -> None:
        """One shimmer across the bar, then the timer is gone."""
        self._stop_sweep()
        self.flashes += 1
        self._frame = 0
        self._timer = self.set_interval(SWEEP_INTERVAL_S, self._advance)
        self.refresh()

    def _advance(self) -> None:
        if self._frame is None:
            self._stop_sweep()
            return
        self._frame += 1
        if self._frame >= norse.SWEEP_STEPS:
            self._stop_sweep()
        self.refresh()

    def _stop_sweep(self) -> None:
        if self._timer is not None:
            self._timer.stop()
            self._timer = None
        self._frame = None

    def render(self) -> Text:
        if not self._active:
            return Text("")
        cells = norse.bridge_line(
            self._merged,
            self._total,
            self.size.width,
            ascii_only=self._ascii_only,
            sweep=self._frame,
        )
        if cells is None:
            return Text("")
        return Text.assemble(*((cell.glyph, self._style(cell.role)) for cell in cells))

    def _style(self, role: str) -> str:
        if role == "label":
            return ""  # inherits the widget's own color (`text-muted` in the stylesheet)
        return self.palette.get(norse.ROLE_VARIABLES[role], "")
