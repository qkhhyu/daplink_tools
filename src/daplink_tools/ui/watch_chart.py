"""Curves of the variable page: values over time, or the latest sample of an array by index.

Series colours are the categorical palette checked for both surfaces of the theme: eight slots in a
fixed order, neighbours distinguishable with colour-vision deficiencies as well. A series keeps its
slot while it is plotted, so turning another one off never repaints it. Four light slots sit below
3:1 on white, so values never depend on the colour alone: the table above lists them, two or more
series get a legend, up to four get their latest value at the end of the line, and the crosshair
lists every series at the time under the pointer.
"""

from __future__ import annotations

import bisect
import html
import math
from array import array

from PySide6.QtCharts import QChart, QChartView, QLegend, QLineSeries, QScatterSeries, QValueAxis
from PySide6.QtCore import QMargins, QPointF, Qt
from PySide6.QtGui import QColor, QFont, QPainter, QPen
from PySide6.QtWidgets import QFrame, QGraphicsLineItem, QGraphicsSimpleTextItem, QLabel, QToolTip

from . import theme

# Checked with the palette validator on the theme surfaces #ffffff and #191d24: worst neighbouring
# pair ΔE 11.8 (light) and 10.1 (dark) under simulated protanopia and deuteranopia, 20.5 and 21.1
# with normal vision. Assigned in this order, never cycled.
SERIES_COLORS = {
    "light": ("#257de0", "#f47230", "#00b894", "#f2a600", "#ee7fac", "#008a17", "#6a4ce2", "#ec4647"),
    "dark": ("#338ced", "#e76624", "#00a888", "#d28e05", "#e24d8b", "#0aac23", "#9887ef", "#eb6263"),
}
MAX_SERIES = len(SERIES_COLORS["light"])
DEFAULT_HISTORY = 100_000
MIN_HISTORY, MAX_HISTORY = 10_000, 1_000_000
WINDOWS = ((10.0, "10 秒"), (30.0, "30 秒"), (60.0, "1 分钟"), (300.0, "5 分钟"), (0.0, "全部"))
DEFAULT_WINDOW = 30.0
END_LABELS = 4  # Up to this many series also show their latest value at the end of the line.
LABEL_MARGIN = 76  # Room right of the plot for those values.
PLAIN_MARGIN = 8
MARKER_POINTS = 64  # A waveform this short marks each element.
MARKER_RADIUS = 4.0  # QLineSeries takes the radius: 8 px points.


def series_color(slot: int) -> str:
    palette = SERIES_COLORS["dark" if theme.current().name == "dark" else "light"]
    return palette[slot % MAX_SERIES]


class History:
    """What one watch sampled, kept for display: sample times and, per numeric item, its values.

    At most ``capacity`` samples stay (the oldest go first, a few hundred at a time); ``dropped`` counts
    those that went. A value that is not a finite number is kept as NaN and never drawn.
    """

    def __init__(self, keys=(), capacity: int = DEFAULT_HISTORY):
        self.capacity = capacity
        self.t = array("d")
        self.values = {key: array("d") for key in keys}
        self.gaps: set = set()  # Keys that have a NaN somewhere: drawn the slower way.
        self.dropped = 0

    def __len__(self) -> int:
        return len(self.t)

    def append(self, t: float, numbers: dict) -> None:
        self.t.append(t)
        for key, column in self.values.items():
            value = numbers.get(key)
            if value is None or not math.isfinite(value):
                value = math.nan
                self.gaps.add(key)
            column.append(value)
        if len(self.t) > self.capacity + max(256, self.capacity // 50):
            self._trim()

    def set_capacity(self, capacity: int) -> None:
        self.capacity = capacity
        self._trim()

    def _trim(self) -> None:
        extra = len(self.t) - self.capacity
        if extra > 0:
            del self.t[:extra]
            for column in self.values.values():
                del column[:extra]
            self.dropped += extra

    def nearest(self, t: float) -> int:
        """The index of the sample closest to ``t``; -1 when there is none."""
        if not self.t:
            return -1
        index = bisect.bisect_left(self.t, t)
        if index >= len(self.t):
            return len(self.t) - 1
        if index > 0 and t - self.t[index - 1] <= self.t[index] - t:
            return index - 1
        return index


def points(t, values, start: int, stop: int, buckets: int, gaps: bool = False) -> list[QPointF]:
    """Samples ``start``–``stop`` as at most about 2 × ``buckets`` points: each bucket gives its lowest and
    highest value in time order, so peaks stay visible however many samples share a pixel."""
    count = stop - start
    if count <= 0:
        return []
    if count <= 2 * buckets:
        return [QPointF(t[i], values[i]) for i in range(start, stop) if values[i] == values[i]]
    out = []
    step = count / buckets
    for bucket in range(buckets):
        first, last = start + int(bucket * step), start + int((bucket + 1) * step)
        if last <= first:
            continue
        segment = values[first:last]
        if gaps:
            finite = [value for value in segment if value == value]
            if not finite:
                continue
            low, high = min(finite), max(finite)
        else:
            low, high = min(segment), max(segment)
        i, j = sorted((first + segment.index(low), first + segment.index(high)))
        out.append(QPointF(t[i], values[i]))
        if j != i:
            out.append(QPointF(t[j], values[j]))
    return out


def nice_step(span: float, ticks: int) -> float:
    """A round tick distance (1, 2, 2.5 or 5 × a power of ten) giving about ``ticks`` ticks."""
    if not span > 0 or not math.isfinite(span):
        return 1.0
    raw = span / max(1, ticks)
    magnitude = 10 ** math.floor(math.log10(raw))
    for factor in (1, 2, 2.5, 5):
        if factor * magnitude >= raw * (1 - 1e-9):
            return factor * magnitude
    return 10 * magnitude


def decimals(step: float) -> int:
    """How many decimals a tick distance needs: 0 for 5, 1 for 0.5, 2 for 0.25."""
    if step >= 1:
        return 0
    text = f"{step:.9f}".rstrip("0")
    return min(9, len(text.split(".")[1]))


def short_number(value: float, integer: bool = False) -> str:
    """A value short enough for the end of a line: 123456, 21.53, 1.235e+07."""
    if not math.isfinite(value):
        return str(value)
    if integer and abs(value) < 1e7:
        return str(int(value))
    return f"{value:.4g}"


def full_number(value: float, integer: bool = False) -> str:
    if not math.isfinite(value):
        return str(value)
    if integer and value == int(value):
        return str(int(value))
    return f"{value:.7g}"


def set_ticks(axis: QValueAxis, low: float, high: float, step: float) -> None:
    """A new range and tick distance, never passing through a state with a great many ticks: QtCharts
    lays out every tick at once, and a range of 3000 at the 0.1 of a range of 2 would be 30,000 of them,
    which holds up the window for seconds."""
    current = axis.tickInterval()
    axis.setTickInterval(max(step, current) if current > 0 else step)
    axis.setRange(low, high)
    axis.setTickInterval(step)


class WatchChart(QChartView):
    """``show_time`` draws a History for the series of ``set_series``; ``show_wave`` one array."""

    def __init__(self, parent=None):
        self._chart = QChart()
        super().__init__(self._chart, parent)
        chart = self._chart
        chart.setBackgroundRoundness(0)
        chart.layout().setContentsMargins(0, 0, 0, 0)
        chart.setMargins(QMargins(4, 4, 8, 0))
        chart.setPlotAreaBackgroundVisible(False)
        legend = chart.legend()
        legend.setAlignment(Qt.AlignmentFlag.AlignTop)
        legend.setMarkerShape(QLegend.MarkerShape.MarkerShapeFromSeries)
        legend.setBackgroundVisible(False)
        self.setRenderHint(QPainter.RenderHint.Antialiasing)
        self.setFrameShape(QFrame.Shape.NoFrame)
        self.setMouseTracking(True)
        self.x_axis, self.y_axis = QValueAxis(), QValueAxis()
        for axis, side in (
            (self.x_axis, Qt.AlignmentFlag.AlignBottom),
            (self.y_axis, Qt.AlignmentFlag.AlignLeft),
        ):
            axis.setTickType(QValueAxis.TickType.TicksDynamic)
            axis.setTickAnchor(0.0)
            axis.setMinorTickCount(0)
            chart.addAxis(axis, side)
        self.mode = "time"
        self.window = DEFAULT_WINDOW
        self.history: History | None = None
        self._entries: list[tuple] = []  # (key, name, slot, integer) in plotting order.
        self._lines: dict = {}
        self._dots: dict = {}
        self._labels: dict = {}
        self._latest: dict = {}  # key -> (t, value) of the last finite point drawn.
        self._wave = self._line("")
        self._wave.setVisible(False)
        self._wave_values: list = []
        self._wave_name = ""
        self._wave_integer = False
        self._y_range: tuple[float, float] | None = None
        self._placing = False
        self.crosshair = QGraphicsLineItem()
        self.crosshair.setZValue(20)
        self.crosshair.hide()
        self.scene().addItem(self.crosshair)
        self.empty = QLabel(self)
        self.empty.setObjectName("chartEmpty")
        self.empty.setProperty("role", "muted")
        self.empty.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.empty.setWordWrap(True)
        self.empty.setMargin(24)
        chart.plotAreaChanged.connect(lambda _area: self._place_labels())
        self.refresh_colors()
        self._sync_visibility()
        self.set_empty("")

    # --- series -----------------------------------------------------------------------------------

    def _line(self, name: str) -> QLineSeries:
        series = QLineSeries()
        series.setName(name)
        self._chart.addSeries(series)
        series.attachAxis(self.x_axis)
        series.attachAxis(self.y_axis)
        return series

    def set_series(self, entries: list[tuple]) -> None:
        """``(key, name, slot, integer)`` per series to plot over time; ``integer``: whole numbers only."""
        wanted = {entry[0]: entry for entry in entries}
        for key in list(self._lines):
            entry = wanted.get(key)
            old = next((e for e in self._entries if e[0] == key), None)
            if entry is None or old is None or old[2] != entry[2]:
                self._drop(key)
        for key, name, _slot, _integer in entries:
            if key not in self._lines:
                self._lines[key] = self._line(name)
                dot = QScatterSeries()
                dot.setMarkerSize(10)  # 8 px of colour inside a 2 px ring of the surface.
                self._chart.addSeries(dot)
                dot.attachAxis(self.x_axis)
                dot.attachAxis(self.y_axis)
                self._dots[key] = dot
                label = QGraphicsSimpleTextItem()
                label.setZValue(15)
                self.scene().addItem(label)
                self._labels[key] = label
            elif self._lines[key].name() != name:
                self._lines[key].setName(name)
        self._entries = list(entries)
        self._y_range = None
        self.refresh_colors()
        self._sync_visibility()

    def _drop(self, key) -> None:
        for store in (self._lines, self._dots):
            series = store.pop(key, None)
            if series is not None:
                self._chart.removeSeries(series)
                series.deleteLater()
        label = self._labels.pop(key, None)
        if label is not None:
            self.scene().removeItem(label)
        self._latest.pop(key, None)

    def set_mode(self, mode: str) -> None:
        if mode != self.mode:
            self.mode = mode
            self._y_range = None
            self.crosshair.hide()
            self._sync_visibility()

    def set_window(self, seconds: float) -> None:
        self.window = seconds

    def _sync_visibility(self) -> None:
        timed = self.mode == "time"
        for key, line in self._lines.items():
            line.setVisible(timed)
            self._dots[key].setVisible(timed)
        self._wave.setVisible(not timed)
        legend = self._chart.legend()
        legend.setVisible(timed and len(self._entries) >= 2)
        for series in (*self._dots.values(), self._wave):
            for marker in legend.markers(series):
                marker.setVisible(False)
        self._place_labels()

    def set_empty(self, text: str) -> None:
        """Show ``text`` instead of the plot; empty text shows the plot again."""
        self.empty.setText(text)
        self.empty.setVisible(bool(text))
        self._chart.setVisible(not text)
        if text:
            self.crosshair.hide()

    @property
    def is_empty(self) -> bool:
        return not self.empty.isHidden()

    # --- colours ----------------------------------------------------------------------------------

    def refresh_colors(self) -> None:
        current = theme.current()
        surface = QColor(current.surface)
        self._chart.setBackgroundBrush(surface)
        self._chart.setBackgroundPen(QPen(Qt.PenStyle.NoPen))
        self.setBackgroundBrush(surface)
        small = QFont(self.font())
        small.setPixelSize(11)
        for axis in (self.x_axis, self.y_axis):
            axis.setGridLinePen(QPen(QColor(current.border), 1))
            axis.setLinePen(QPen(QColor(current.border_strong), 1))
            axis.setLabelsColor(QColor(current.text_secondary))
            axis.setLabelsFont(small)
        legend = self._chart.legend()
        legend.setLabelColor(QColor(current.text_secondary))
        font = QFont(self.font())
        font.setPixelSize(12)
        legend.setFont(font)
        for key, _name, slot, _integer in self._entries:
            color = QColor(series_color(slot))
            self._lines[key].setPen(self._pen(color))
            dot = self._dots[key]
            dot.setColor(color)
            dot.setBorderColor(surface)
            dot.setPen(QPen(surface, 2))
            label = self._labels[key]
            label.setBrush(QColor(current.text_secondary))
            label.setFont(small)
        wave = QColor(series_color(0))
        self._wave.setPen(self._pen(wave))
        self._wave.setColor(wave)
        self.crosshair.setPen(QPen(QColor(current.text_muted), 1))

    @staticmethod
    def _pen(color: QColor) -> QPen:
        pen = QPen(color, 2)
        pen.setCapStyle(Qt.PenCapStyle.RoundCap)
        pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
        return pen

    # --- drawing ----------------------------------------------------------------------------------

    def show_time(self, history: History | None) -> None:
        """Draw the window of ``history`` that ends with its latest sample."""
        self.history = history
        if self.mode != "time" or history is None or not len(history) or not self._entries:
            return
        t = history.t
        last = t[-1]
        if self.window:
            low = max(t[0], last - self.window) if last - t[0] >= self.window else t[0]
            high = max(last, low + self.window)
        else:
            low, high = t[0], max(last, t[0] + 1.0)
        start = bisect.bisect_left(t, low)
        buckets = max(50, int(self._chart.plotArea().width()))
        lowest, highest = math.inf, -math.inf
        for key, _name, _slot, _integer in self._entries:
            column = history.values.get(key)
            if column is None:
                continue
            drawn = points(t, column, start, len(t), buckets, key in history.gaps)
            self._lines[key].replace(drawn)
            if drawn:
                lowest = min(lowest, min(p.y() for p in drawn))
                highest = max(highest, max(p.y() for p in drawn))
                end = drawn[-1]
                self._latest[key] = (end.x(), end.y())
                self._dots[key].replace([end])
            else:
                self._latest.pop(key, None)
                self._dots[key].clear()
        self._set_x(low, high, " s")
        self._set_y(lowest, highest)
        self._place_labels()

    def show_wave(self, name: str, numbers: list | None, integer: bool = False) -> None:
        """The latest value of an array, element by element; None elements are left out."""
        self._wave_name, self._wave_integer = name, integer
        self._wave_values = list(numbers or [])
        if self.mode != "wave":
            return
        drawn = [
            QPointF(index, value)
            for index, value in enumerate(self._wave_values)
            if value is not None and math.isfinite(value)
        ]
        self._wave.setName(name)
        self._wave.setPointsVisible(len(self._wave_values) <= MARKER_POINTS)
        self._wave.setMarkerSize(MARKER_RADIUS)
        self._wave.replace(drawn)
        count = len(self._wave_values)
        # Half an element of room at both ends, so the first and the last point are drawn whole.
        self._set_x(-0.5, max(1, count - 1) + 0.5, "", whole=True)
        values = [p.y() for p in drawn]
        self._set_y(min(values, default=math.inf), max(values, default=-math.inf))

    def _set_x(self, low: float, high: float, unit: str, whole: bool = False) -> None:
        width = self._chart.plotArea().width() or self.width()
        step = nice_step(high - low, max(2, int(width // 90)))
        if whole:
            step = max(1.0, math.ceil(step))
        set_ticks(self.x_axis, low, high, step)
        self.x_axis.setLabelFormat(f"%.{decimals(step)}f{unit}")

    def _set_y(self, lowest: float, highest: float) -> None:
        if not math.isfinite(lowest) or not math.isfinite(highest):
            lowest, highest = 0.0, 1.0
        if highest == lowest:
            pad = abs(highest) * 0.1 or 1.0
            lowest, highest = lowest - pad, highest + pad
        else:
            pad = (highest - lowest) * 0.05
            lowest, highest = lowest - pad, highest + pad
        height = self._chart.plotArea().height() or self.height()
        step = nice_step(highest - lowest, max(2, int(height // 48)))
        low, high = math.floor(lowest / step) * step, math.ceil(highest / step) * step
        current = self._y_range
        # Grow at once, shrink only when the data uses less than half: the axis does not jitter.
        if current is not None and current[0] <= low and high <= current[1]:
            if (high - low) >= (current[1] - current[0]) * 0.5:
                low, high = current
                step = nice_step(high - low, max(2, int(height // 48)))
        self._y_range = (low, high)
        set_ticks(self.y_axis, low, high, step)
        self.y_axis.setLabelFormat(f"%.{decimals(step)}f" if step < 1 or abs(high) < 1e7 else "%.3g")

    def _place_labels(self) -> None:
        """Latest values at the ends of up to four lines; none when two would overlap, since nudging
        them apart would part them from their lines (the legend and the crosshair still say it). The
        room right of the plot is kept only while they show."""
        if self._placing:
            return
        self._placing = True
        try:
            placed = self._label_places()
            margins = self._chart.margins()
            right = LABEL_MARGIN if placed else PLAIN_MARGIN
            if margins.right() != right:
                self._chart.setMargins(QMargins(margins.left(), margins.top(), right, margins.bottom()))
            area = self._chart.plotArea()
            for y, label in placed:
                label.setPos(area.right() + 10, y)
            visible = {id(label) for _, label in placed}
            for label in self._labels.values():
                label.setVisible(id(label) in visible)
        finally:
            self._placing = False

    def _label_places(self) -> list[tuple[float, QGraphicsSimpleTextItem]]:
        """(top, label) for each end label, or nothing when they are off or two would overlap."""
        if self.mode != "time" or not 0 < len(self._entries) <= END_LABELS or self.is_empty:
            return []
        area = self._chart.plotArea()
        placed = []
        for key, _name, _slot, integer in self._entries:
            latest = self._latest.get(key)
            if latest is None:
                continue
            label = self._labels[key]
            label.setText(short_number(latest[1], integer))
            point = self._chart.mapToPosition(QPointF(*latest), self._lines[key])
            height = label.boundingRect().height()
            placed.append((min(max(point.y(), area.top()), area.bottom()) - height / 2, height, label))
        placed.sort(key=lambda entry: entry[0])
        if any(below[0] - above[0] < above[1] for above, below in zip(placed, placed[1:])):
            return []
        return [(y, label) for y, _height, label in placed]

    def labels_shown(self) -> list[str]:
        return [label.text() for label in self._labels.values() if label.isVisible()]

    # --- pointer ----------------------------------------------------------------------------------

    def resizeEvent(self, event) -> None:  # noqa: N802
        super().resizeEvent(event)
        self.empty.setGeometry(self.rect())

    def leaveEvent(self, event) -> None:  # noqa: N802
        super().leaveEvent(event)
        self.crosshair.hide()
        QToolTip.hideText()

    def mouseMoveEvent(self, event) -> None:  # noqa: N802
        super().mouseMoveEvent(event)
        text, x = self.readout(event.position())
        area = self._chart.plotArea()
        if not text:
            self.crosshair.hide()
            QToolTip.hideText()
            return
        self.crosshair.setLine(x, area.top(), x, area.bottom())
        self.crosshair.show()
        QToolTip.showText(event.globalPosition().toPoint(), text, self)

    def readout(self, position: QPointF) -> tuple[str, float]:
        """The tooltip at ``position`` (HTML) and the x of the sample it snapped to; ("", 0) outside."""
        area = self._chart.plotArea()
        if self.is_empty or not area.contains(position):
            return "", 0.0
        current = theme.current()
        muted = current.text_secondary
        if self.mode == "wave":
            if not self._wave_values:
                return "", 0.0
            value = self._chart.mapToValue(position, self._wave)
            index = min(max(round(value.x()), 0), len(self._wave_values) - 1)
            number = self._wave_values[index]
            shown = "—" if number is None else full_number(number, self._wave_integer)
            x = self._chart.mapToPosition(QPointF(index, 0), self._wave).x()
            rows = [
                f"<b>{html.escape(shown)}</b>&nbsp;&nbsp;<span style='color:{muted}'>"
                f"{html.escape(self._wave_name)}[{index}]</span>"
            ]
            return "<div style='white-space:nowrap'>" + "<br>".join(rows) + "</div>", x
        history = self.history
        if history is None or not len(history) or not self._entries:
            return "", 0.0
        reference = self._lines[self._entries[0][0]]
        index = history.nearest(self._chart.mapToValue(position, reference).x())
        t = history.t[index]
        x = self._chart.mapToPosition(QPointF(t, 0), reference).x()
        rows = [f"<span style='color:{muted}'>{t:.3f} s</span>"]
        for key, name, slot, integer in self._entries:
            column = history.values.get(key)
            value = column[index] if column is not None else math.nan
            shown = "—" if value != value else full_number(value, integer)
            rows.append(
                f"<span style='color:{series_color(slot)}'>━━</span>&nbsp;<b>{html.escape(shown)}</b>"
                f"&nbsp;&nbsp;<span style='color:{muted}'>{html.escape(name)}</span>"
            )
        return "<div style='white-space:nowrap'>" + "<br>".join(rows) + "</div>", x
