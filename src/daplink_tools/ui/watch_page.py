"""Variable page: watch firmware variables by name or by address while the target runs.

Like the other pages it never talks to the worker. MainWindow runs the ``watch_*`` commands
(connecting first, without reset or halt) and passes the worker's ``watch_*`` events here. The rest
stays in this process (docs/watch-api.md): the ELF is indexed on a background thread, expressions
become items, samples are decoded here and kept for display, and records are written by a second
background thread, so a slow disk holds up neither the window nor the probe.
"""

from __future__ import annotations

import base64
import binascii
import time
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path

from PySide6.QtCore import QAbstractTableModel, QModelIndex, QPointF, Qt, QTimer, QUrl, Signal
from PySide6.QtGui import (
    QColor,
    QDesktopServices,
    QGuiApplication,
    QKeySequence,
    QPainter,
    QPen,
    QPixmap,
    QShortcut,
    QStandardItem,
    QStandardItemModel,
)
from PySide6.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QComboBox,
    QCompleter,
    QFileDialog,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QHeaderView,
    QInputDialog,
    QLabel,
    QListView,
    QMenu,
    QScrollArea,
    QSpinBox,
    QSplitter,
    QTableView,
    QVBoxLayout,
    QWidget,
)

from daplink_tools.core import watch as core
from daplink_tools.core.elf import load_elf, type_label
from daplink_tools.core.models import ToolError, number
from daplink_tools.core.watchrecord import WatchRecord
from daplink_tools.paths import default_watch_dir, folder_from, saved_dir

from . import icons, theme
from .pages import Page
from .tasks import Tasks
from .watch_chart import (
    DEFAULT_HISTORY,
    DEFAULT_WINDOW,
    MAX_HISTORY,
    MAX_SERIES,
    MIN_HISTORY,
    WINDOWS,
    History,
    WatchChart,
    series_color,
)
from .widgets import (
    AutoStack,
    Dot,
    ElidedLabel,
    FileDropEdit,
    Popover,
    Segmented,
    button,
    card,
    combo,
    divider,
    hex_address,
    label,
    line_edit,
    mono_font,
    native_path,
    set_prop,
    vline,
)

ELF_SUFFIXES = (".elf", ".axf", ".out")
DEFAULT_INTERVAL = 100
MIN_INTERVAL, MAX_INTERVAL = 10, 60000
REFRESH_MS = 200  # Values and curves are redrawn at most this often, however fast the samples come.
SEARCH_LIMIT = 60
HISTORY_CHOICES = (10_000, 100_000, 1_000_000)
PANEL_WIDTH = 300
NARROW_WIDTH = 1060  # A narrower page hides the panel, as the RTT page does; the button still opens it.
NOTE_MS = 6000  # How long a note about what was added stays; errors stay until the next action.
COLUMNS = ("曲线", "表达式", "当前值", "类型", "地址", "来源")
PLOT, EXPRESSION, VALUE, TYPE, ADDRESS, SOURCE = range(len(COLUMNS))
KIND_LABELS = {
    "u8": "uint8",
    "u16": "uint16",
    "u32": "uint32",
    "u64": "uint64",
    "i8": "int8",
    "i16": "int16",
    "i32": "int32",
    "i64": "int64",
    "f32": "float (f32)",
    "f64": "double (f64)",
    "bool": "bool",
    "char": "char",
    "pointer": "指针",
    "bytes": "字节（十六进制）",
}
SIZE_KINDS = {1: "u8", 2: "u16", 4: "u32", 8: "u64"}
FLOAT_KINDS = {"f32", "f64"}
ACTIVE_STATES = {"running", "paused", "waiting", "error"}
PAUSED = {
    "user": ("已暂停", "warning"),
    "operation": ("前台任务进行中，采样暂停", "accent"),
    "target_written": ("固件已写入，采样已暂停", "warning"),
    "operation_failed": ("任务失败，采样保持暂停", "warning"),
}
STOPPED = {
    "user": "已停止",
    "replaced": "已按新的观察项重新开始",
    "connect": "重新连接时已停止",
    "disconnect": "断开连接时已停止",
    "shutdown": "后端退出时已停止",
    "worker_exited": "后端已停止",
}
CPU_TEXT = {"RUNNING": "运行中", "HALTED": "已暂停", "SLEEPING": "睡眠", "LOCKUP": "锁死", "RESET": "复位中"}


# --- presenting items ------------------------------------------------------------------------------


def type_text(item: dict) -> str:
    """``uint32_t``, ``uint8_t : 1`` for a bit-field, ``float · 大端`` when read big-endian."""
    text = type_label(item["type"])
    if item.get("bits"):
        text += f" : {item['bits']['size']}"
    if item.get("endian") == "big" and item["size"] > 1:
        text += " · 大端"
    return text


def address_text(item: dict) -> str:
    text = hex_address(item["address"])
    return f"{text} 位 {item['bits']['offset']}" if item.get("bits") else text


def source_text(item: dict) -> str:
    source = item.get("source") or {}
    kind = source.get("kind")
    if kind == "dwarf":
        where = source.get("file") or "调试信息"
        return f"{where}:{source['line']}" if source.get("line") else where
    return {"symtab": "符号表", "manual": "手动"}.get(kind, "—")


def source_tip(item: dict) -> str:
    source = item.get("source") or {}
    kind = source.get("kind")
    if kind == "dwarf":
        lines = [f"调试信息：变量 {source.get('variable', '')}"]
        if source.get("file"):
            lines.append(
                f"声明于 {source['file']}" + (f" 第 {source['line']} 行" if source.get("line") else "")
            )
    elif kind == "symtab":
        lines = [f"符号表：{source.get('symbol', '')}，没有类型信息", "右键可以选择按什么类型读取"]
    else:
        lines = ["手动填写的地址和类型，不随固件变化"]
    if source.get("elf_sha256"):
        lines.append(f"ELF SHA256 {source['elf_sha256'][:16]}…")
    return "\n".join(lines)


def innermost_kind(item: dict) -> str:
    info = item["type"]
    while info["kind"] == "array":
        info = info["element"]
    return info["kind"]


def scalar_numeric(item: dict | None) -> bool:
    """Whether ``item`` gives one number per sample, to plot over time."""
    return item is not None and item["type"]["kind"] != "array" and core.plottable(item)


def numeric_array(item: dict | None) -> bool:
    """Whether ``item`` gives a row of numbers per sample, to show as a waveform."""
    return item is not None and item["type"]["kind"] == "array" and core.plottable(item)


def whole_numbers(item: dict) -> bool:
    return innermost_kind(item) not in FLOAT_KINDS


def state_text(snapshot: dict) -> tuple[str, str]:
    """Title and level of the watch state, as the header shows it."""
    state, reason = snapshot.get("state", "stopped"), snapshot.get("reason", "")
    if state == "running":
        return "采样中", "success"
    if state == "paused":
        return PAUSED.get(reason, ("已暂停", "warning"))
    if state == "waiting":
        return "连接中断，等待恢复", "warning"
    if state == "error":
        return "读取失败", "danger"
    if snapshot.get("stream_id"):
        return STOPPED.get(reason, "已停止"), "neutral"
    return "未开始", "neutral"


def record_default() -> str:
    """Where records go unless the user chose another folder."""
    return native_path(str(default_watch_dir()))


@lru_cache(maxsize=64)
def line_key(color: str, ratio: float) -> QPixmap:
    """A short stroke of a series colour: the key of a plotted row, as in the legend."""
    pixmap = QPixmap(round(20 * ratio), round(12 * ratio))
    pixmap.setDevicePixelRatio(ratio)
    pixmap.fill(Qt.GlobalColor.transparent)
    painter = QPainter(pixmap)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    pen = QPen(QColor(color), 2.5)
    pen.setCapStyle(Qt.PenCapStyle.RoundCap)
    painter.setPen(pen)
    painter.drawLine(QPointF(3, 6), QPointF(17, 6))
    painter.end()
    return pixmap


def _ratio() -> float:
    screen = QGuiApplication.primaryScreen()
    return screen.devicePixelRatio() if screen is not None else 1.0


# --- rows and the stream being sampled ------------------------------------------------------------


@dataclass
class Row:
    """One line of the table. ``spec`` is how a project file keeps it: ``{"expression"}`` (with ``kind``,
    ``count`` and ``endian`` for a symbol read as a chosen type) or ``{"address", "kind", "count",
    "endian"}``. ``item`` is None until the expression resolves (``pending``) or when it cannot."""

    uid: int
    spec: dict
    item: dict | None = None
    pending: bool = False
    error: str = ""
    sha: str = ""  # The ELF the item was resolved in.
    plot: bool = False
    slot: int | None = None
    value: object = None
    read: bool = False  # ``value`` comes from the watch being shown.

    @property
    def name(self) -> str:
        if self.item is not None:
            return self.item["expression"]
        return self.spec.get("expression") or str(self.spec.get("address", ""))


@dataclass
class Stream:
    """A watch the worker runs: the items behind its ranges, in order, and what came of it."""

    id: str
    items: list[tuple[int, dict]]  # (row uid, item)
    started: str
    interval_ms: int
    scalars: list[tuple[int, int, dict]] = field(default_factory=list)  # (index, uid, item)
    ended: bool = False
    last: dict | None = None  # seq, t, cpu and span_ms of the latest sample.
    recorded: bool = False  # A record file was written for it.


# --- the table ------------------------------------------------------------------------------------


class WatchModel(QAbstractTableModel):
    """The rows; values are formatted when painted, so the hexadecimal switch costs nothing."""

    plot_toggled = Signal(int, bool)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.rows: list[Row] = []
        self.hex_mode = False
        self.symbolize = None

    def rowCount(self, parent=QModelIndex()):  # noqa: N802
        return 0 if parent.isValid() else len(self.rows)

    def columnCount(self, parent=QModelIndex()):  # noqa: N802
        return 0 if parent.isValid() else len(COLUMNS)

    def headerData(self, section, orientation, role=Qt.ItemDataRole.DisplayRole):  # noqa: N802
        if orientation != Qt.Orientation.Horizontal:
            return None
        if role == Qt.ItemDataRole.DisplayRole:
            return COLUMNS[section]
        if role == Qt.ItemDataRole.ToolTipRole and section == PLOT:
            return f"勾选的数值随时间画在下方，最多 {MAX_SERIES} 条；数组在“数组波形”中查看"
        return None

    def flags(self, index):
        flags = Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsSelectable
        if index.isValid() and index.column() == PLOT and scalar_numeric(self.rows[index.row()].item):
            flags |= Qt.ItemFlag.ItemIsUserCheckable
        return flags

    def value_text(self, row: Row, limit: int = 16) -> str:
        if row.item is None:
            return "—"
        if not row.read:
            return "—"
        try:
            return core.format_value(
                row.item, row.value, hex_mode=self.hex_mode, symbolize=self.symbolize, limit=limit
            )
        except Exception:  # A value the type does not describe; the record keeps the bytes.
            return "无法解码"

    def data(self, index, role=Qt.ItemDataRole.DisplayRole):
        if not index.isValid():
            return None
        row, column = self.rows[index.row()], index.column()
        item = row.item
        if role == Qt.ItemDataRole.DisplayRole:
            if column == PLOT:
                return None
            if column == EXPRESSION:
                return row.name
            if item is None:
                return "解析中…" if column == VALUE and row.pending else "—"
            if column == VALUE:
                return self.value_text(row)
            if column == TYPE:
                return type_text(item)
            if column == ADDRESS:
                return address_text(item)
            return source_text(item)
        if role == Qt.ItemDataRole.CheckStateRole and column == PLOT and scalar_numeric(item):
            return Qt.CheckState.Checked if row.plot else Qt.CheckState.Unchecked
        if role == Qt.ItemDataRole.DecorationRole and column == PLOT and row.plot and row.slot is not None:
            return line_key(series_color(row.slot), _ratio())
        if role == Qt.ItemDataRole.ForegroundRole:
            current = theme.current()
            if row.error:
                return QColor(current.danger if column == EXPRESSION else current.text_muted)
            if item is None or (column == VALUE and not row.read):
                return QColor(current.text_muted)
            if column in (TYPE, ADDRESS, SOURCE):
                return QColor(current.text_secondary)
            return QColor(current.text)
        if role == Qt.ItemDataRole.FontRole and column in (VALUE, ADDRESS):
            return mono_font(12)
        if role == Qt.ItemDataRole.ToolTipRole:
            return self._tip(row, column)
        return None

    def _tip(self, row: Row, column: int) -> str | None:
        item = row.item
        if row.error:
            return f"{row.name}\n{row.error}"
        if item is None:
            return "正在加载 ELF，完成后解析" if row.pending else None
        if column == PLOT:
            if scalar_numeric(item):
                return "在下方画出随时间的变化" if not row.plot else "已画在下方；取消勾选不再画"
            if numeric_array(item):
                return "数组：在“数组波形”中查看最新一次采样，或右键添加单个元素"
            return "文本和字节不能画曲线"
        if column == VALUE:
            if not row.read:
                return "开始采样后显示；采样中添加的项，重新开始后读取"
            return self.value_text(row, limit=64)
        if column == ADDRESS:
            end = item["address"] + item["size"] - 1
            text = f"{hex_address(item['address'])} – {hex_address(end)}（{item['size']} 字节）"
            if item.get("bits"):
                bits = item["bits"]
                text += f"\n位域：第 {bits['offset']} 位起，共 {bits['size']} 位"
            return text
        if column == SOURCE:
            return source_tip(item)
        if column == TYPE:
            return type_text(item)
        return item["expression"]

    def setData(self, index, value, role=Qt.ItemDataRole.EditRole):  # noqa: N802
        if role != Qt.ItemDataRole.CheckStateRole or index.column() != PLOT:
            return False
        checked = (
            Qt.CheckState(value) == Qt.CheckState.Checked
            if isinstance(value, int)
            else (value == Qt.CheckState.Checked)
        )
        self.plot_toggled.emit(self.rows[index.row()].uid, checked)
        return True

    # rows

    def row(self, uid: int) -> Row | None:
        return next((row for row in self.rows if row.uid == uid), None)

    def position(self, uid: int) -> int:
        return next((index for index, row in enumerate(self.rows) if row.uid == uid), -1)

    def append(self, rows: list[Row]) -> None:
        if not rows:
            return
        start = len(self.rows)
        self.beginInsertRows(QModelIndex(), start, start + len(rows) - 1)
        self.rows.extend(rows)
        self.endInsertRows()

    def remove(self, uids: set[int]) -> None:
        self.beginResetModel()
        self.rows = [row for row in self.rows if row.uid not in uids]
        self.endResetModel()

    def reset(self, rows: list[Row]) -> None:
        self.beginResetModel()
        self.rows = list(rows)
        self.endResetModel()

    def changed(self, uid: int | None = None, columns: tuple[int, int] = (PLOT, SOURCE)) -> None:
        """Repaint one row, or with None every row; only ``columns`` (first, last)."""
        if not self.rows:
            return
        if uid is None:
            first, last = 0, len(self.rows) - 1
        else:
            first = last = self.position(uid)
            if first < 0:
                return
        self.dataChanged.emit(self.index(first, columns[0]), self.index(last, columns[1]))


class Split(QSplitter):
    """The table above the curves. It takes the height that is left and asks for no more than its
    minimum: a wrapping banner makes the page lay out by height-for-width, which uses preferred sizes,
    and the preferred size of the table and the chart would make the page scroll."""

    def sizeHint(self):  # noqa: N802
        return self.minimumSizeHint()


# --- adding by address -----------------------------------------------------------------------------


class TypeForm(Popover):
    """Address, type, count and byte order: a new item by address, or the type to read a symbol as."""

    submitted = Signal(dict)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.frame.setMinimumWidth(320)
        self.heading = label("按地址添加", "title")
        self.body.addWidget(self.heading)
        grid = QGridLayout()
        grid.setHorizontalSpacing(10)
        grid.setVerticalSpacing(10)
        self.address = line_edit(mono=True, placeholder="例如 0x20000100")
        self.kind = combo()
        for kind in core.MANUAL_KINDS:
            self.kind.addItem(KIND_LABELS.get(kind, kind), kind)
        self.kind.setCurrentIndex(self.kind.findData("u32"))
        self.count = QSpinBox()
        self.count.setRange(1, core.MAX_ITEM_BYTES)
        self.count.setToolTip("大于 1 时按数组读取；类型为字节时是字节数")
        self.endian = Segmented(["小端", "大端"])
        for row, (name, widget) in enumerate(
            (("地址", self.address), ("类型", self.kind), ("数量", self.count), ("字节序", self.endian))
        ):
            grid.addWidget(label(name, "field"), row, 0)
            grid.addWidget(widget, row, 1)
        self.body.addLayout(grid)
        self.note = label("地址须在内存图的 RAM 或 Flash 内；外设寄存器请用寄存器查看。", "muted", wrap=True)
        self.body.addWidget(self.note)
        self.error = label("", "danger", wrap=True)
        self.error.hide()
        self.body.addWidget(self.error)
        actions = QHBoxLayout()
        actions.addStretch(1)
        actions.addWidget(button("取消", self.hide, variant="ghost"))
        self.ok = button("添加", self._submit, variant="primary")
        actions.addWidget(self.ok)
        self.body.addLayout(actions)
        self.address.returnPressed.connect(self._submit)
        self.uid: int | None = None  # The row whose type is chosen; None: a new item.

    def open_new(self, anchor: QWidget) -> None:
        self.uid = None
        self.heading.setText("按地址添加")
        self.ok.setText("添加")
        self.address.setReadOnly(False)
        self.note.show()
        self._open(anchor)
        self.address.setFocus()
        self.address.selectAll()

    def open_retype(self, anchor: QWidget, uid: int, item: dict) -> None:
        """Choose how to read ``item`` (a symbol-table entry or a manual address)."""
        self.uid = uid
        self.heading.setText(f"按类型读取 {item['expression']}")
        self.ok.setText("确定")
        self.address.setText(hex_address(item["address"]))
        self.address.setReadOnly(True)
        self.note.hide()
        info = item["type"]
        if info["kind"] == "bytes":
            kind = SIZE_KINDS.get(item["size"])
            count = 1 if kind else item["size"]
            kind = kind or "bytes"
        elif info["kind"] == "array":
            kind, count = info["element"]["kind"], info["count"]
        else:
            kind, count = info["kind"], 1
        index = self.kind.findData(kind)
        self.kind.setCurrentIndex(index if index >= 0 else self.kind.findData("bytes"))
        self.count.setValue(count)
        self.endian.setCurrentIndex(1 if item.get("endian") == "big" else 0)
        self._open(anchor)

    def _open(self, anchor: QWidget) -> None:
        self.error.hide()
        self.show_below(anchor)

    def values(self) -> dict:
        return {
            "address": self.address.text().strip(),
            "kind": self.kind.currentData(),
            "count": self.count.value(),
            "endian": "big" if self.endian.currentIndex() == 1 else "little",
        }

    def _submit(self) -> None:
        self.submitted.emit(self.values())

    def show_error(self, text: str) -> None:
        self.error.setText(text)
        self.error.show()
        self.adjustSize()


# --- background jobs of a record -------------------------------------------------------------------


def _open_record(holder: dict, folder: str, items: list[dict], options: dict) -> dict:
    holder["record"] = WatchRecord(folder, items, **options)
    return holder["record"].summary()


def _write_record(holder: dict, samples: list[dict]):
    record = holder.get("record")
    if record is None or holder["failed"] or holder["closed"]:
        return None
    try:
        record.write(samples)
    except BaseException:
        holder["failed"] = True  # Later writes of this record are dropped; one failure is reported.
        raise
    return record.rows


def _close_record(holder: dict, reason: str, missed: int):
    record = holder.get("record")
    if record is None or holder["closed"]:
        return None
    holder["closed"] = True
    return record.close(reason, missed)


# --- the page --------------------------------------------------------------------------------------


class WatchPage(Page):
    start_requested = Signal()
    pause_requested = Signal()
    resume_requested = Signal()
    stop_requested = Signal()

    def __init__(self, parent=None):
        super().__init__(
            "变量观察",
            "按周期读取固件中的变量：在 ELF 中搜索、输入表达式，或按地址添加。采样在后台进行，不暂停目标。",
            parent,
            max_width=1680,
        )
        self.elf = None
        self._elf_token = 0
        self._elf_wanted = ""  # The path last asked to load.
        self._elf_note = ""  # loading, scanning or failed; empty when settled.
        self._elf_problem = ""
        self._scan_problem = ""
        self._uid = 0
        self.snapshot: dict = {"state": "stopped"}
        self.stream: Stream | None = None
        self._starting: list[tuple[int, dict]] | None = None
        self.history = History()
        self._program_file = ""
        self._rtt_elf = ""
        self._regions: list[dict] = []
        self._device: dict = {}
        self._allowed = {"start": False, "control": False}
        self._supported = True
        self._record_dir = record_default()
        self._record: dict | None = None  # The record being written: see _start_record.
        self._last_record: dict | None = None
        self._state_banner = False
        self._fresh = None  # A rebuilt ELF found after flashing, waiting for "重新解析并开始".
        self._wave_uid: int | None = None
        self._history_size = DEFAULT_HISTORY
        self._render_ms = 0.0
        self._drawn = True  # The chart shows the latest data.
        self.loader = Tasks(self)  # Loading and scanning ELF files.
        self.writer = Tasks(self)  # Records, one write after another.
        self._refresh_timer = QTimer(self)
        self._refresh_timer.setSingleShot(True)
        self._refresh_timer.timeout.connect(self._refresh)
        self._search_timer = QTimer(self)
        self._search_timer.setSingleShot(True)
        self._search_timer.setInterval(120)
        self._search_timer.timeout.connect(self._search)
        self._entered: str | None = None  # Typed or chosen in the search box, added right after.
        self._note_timer = QTimer(self)
        self._note_timer.setSingleShot(True)
        self._note_timer.setInterval(NOTE_MS)
        self._note_timer.timeout.connect(lambda: self._note(""))
        self._panel_wanted = True  # The operator's choice; a narrow page hides the panel anyway.
        self._narrow = False

        self._build_header()
        row = QHBoxLayout()
        row.setSpacing(16)
        self.split = Split(Qt.Orientation.Vertical)
        self.split.setObjectName("watchSplit")
        self.split.setChildrenCollapsible(False)
        self.split.setHandleWidth(14)
        self.split.addWidget(self._build_items())
        self.split.addWidget(self._build_chart())
        self.split.setStretchFactor(0, 1)
        self.split.setStretchFactor(1, 1)
        row.addWidget(self.split, 1)
        self.panel = self._build_panel()
        row.addWidget(self.panel)
        self.body.addLayout(row, 1)
        self.form = TypeForm(self)
        self.form.submitted.connect(self._form_submitted)
        find = QShortcut(QKeySequence(QKeySequence.StandardKey.Find), self)
        find.setContext(Qt.ShortcutContext.WidgetWithChildrenShortcut)
        find.activated.connect(lambda: (self.search.setFocus(), self.search.selectAll()))
        self._show_elf()
        self._show_state()
        self._show_record()
        self._rows_changed()

    # --- building --------------------------------------------------------------------------------

    def _build_header(self) -> None:
        """Title, watch state and actions in one row, so the table and the curves get the height."""
        self.subtitle.hide()
        self.title.setToolTip(self.subtitle.text())
        self.header.setStretch(0, 0)
        self.header.insertWidget(1, vline())
        state = QHBoxLayout()
        state.setSpacing(8)
        self.state_dot = Dot()
        self.state_title = QLabel()
        self.state_title.setObjectName("sessionState")
        self.state_detail = ElidedLabel("", "muted", Qt.TextElideMode.ElideRight)
        self.state_detail.setMinimumWidth(0)
        state.addWidget(self.state_dot)
        state.addWidget(self.state_title)
        state.addWidget(self.state_detail, 1)
        self.header.insertLayout(2, state, 1)
        self.record_button = button(
            "记录", variant="toggle", tooltip="把每个采样写入 CSV 文件（Excel 可直接打开）"
        )
        self.record_button.setCheckable(True)
        icons.bind(self.record_button, "record", "text_secondary", checked_role="danger")
        self.record_button.toggled.connect(self._record_toggled)
        self.pause_button = button("暂停", self._pause_or_resume, icon_name="pause")
        self.stop_button = button(
            "停止", self.stop_requested.emit, icon_name="stop", tooltip="停止采样；数值和曲线保留"
        )
        self.start_button = button(
            "开始采样",
            self.start_requested.emit,
            variant="primary",
            icon_name="play",
            tooltip="未连接时先以附加方式连接：不复位、不暂停目标",
        )
        self.panel_button = button("设置", variant="toggle", tooltip="ELF、采样周期、显示历史和记录目录")
        self.panel_button.setCheckable(True)
        self.panel_button.setChecked(True)
        icons.bind(self.panel_button, "settings", "text_secondary", checked_role="accent")
        self.panel_button.toggled.connect(self._panel_toggled)
        for widget in (
            self.record_button,
            self.pause_button,
            self.stop_button,
            self.start_button,
            self.panel_button,
        ):
            self.header_actions.addWidget(widget)

    def _build_items(self) -> QWidget:
        frame, layout = card(margins=(16, 14, 16, 12), spacing=10)
        frame.setMinimumHeight(170)
        head = QHBoxLayout()
        head.setSpacing(8)
        head.addWidget(label("观察项", "title"))
        self.count_label = label("", "muted")
        head.addWidget(self.count_label)
        head.addStretch(1)
        self.hex_button = button("十六进制", variant="toggle", tooltip="整数按十六进制显示")
        self.hex_button.setCheckable(True)
        icons.bind(self.hex_button, "hex", "text_secondary", checked_role="accent")
        self.hex_button.toggled.connect(self._hex_toggled)
        self.remove_button = button(
            "删除",
            self._remove_selected,
            variant="ghost",
            icon_name="trash",
            tooltip="删除选中的观察项（Delete）",
        )
        head.addWidget(self.hex_button)
        head.addWidget(self.remove_button)
        layout.addLayout(head)

        add = QHBoxLayout()
        add.setSpacing(8)
        self.search = line_edit(placeholder="搜索变量，或输入表达式后回车，例如 g_state.mode、g_samples[3]")
        self.search.setClearButtonEnabled(True)
        self.search_model = QStandardItemModel(self)
        self.completer = QCompleter(self.search_model, self)
        self.completer.setCompletionMode(QCompleter.CompletionMode.UnfilteredPopupCompletion)
        self.completer.setCompletionRole(Qt.ItemDataRole.UserRole)
        self.completer.setMaxVisibleItems(12)
        popup = QListView()
        popup.setObjectName("watchCompleter")
        self.completer.setPopup(popup)
        self.search.setCompleter(self.completer)
        self.completer.activated[str].connect(self._search_entered)
        self.search.textEdited.connect(lambda _: self._search_timer.start())
        self.search.returnPressed.connect(lambda: self._search_entered(self.search.text()))
        self.add_button = button("添加", lambda: self.add_expression(self.search.text()), icon_name="plus")
        self.manual_button = button("按地址添加…", self._open_manual, tooltip="填写地址和类型，不需要 ELF")
        add.addWidget(self.search, 1)
        add.addWidget(self.add_button)
        add.addWidget(self.manual_button)
        layout.addLayout(add)
        self.add_note = label("", "hint", wrap=True)
        self.add_note.hide()
        layout.addWidget(self.add_note)

        self.items_stack = AutoStack()
        self.empty_items = label("", "muted", wrap=True)
        self.empty_items.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.empty_items.setMinimumHeight(80)
        self.items_stack.addWidget(self.empty_items)
        self.model = WatchModel(self)
        self.model.plot_toggled.connect(self._plot_toggled)
        self.table = QTableView()
        self.table.setObjectName("watchTable")
        self.table.setModel(self.model)
        self.table.verticalHeader().hide()
        self.table.verticalHeader().setDefaultSectionSize(28)
        self.table.setShowGrid(False)
        self.table.setWordWrap(False)
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.table.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.table.customContextMenuRequested.connect(self._context_menu)
        header = self.table.horizontalHeader()
        header.setHighlightSections(False)
        header.setDefaultAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
        header.setMinimumSectionSize(40)
        for column, mode in (
            (PLOT, QHeaderView.ResizeMode.Fixed),
            (EXPRESSION, QHeaderView.ResizeMode.Interactive),
            (VALUE, QHeaderView.ResizeMode.Stretch),
            (TYPE, QHeaderView.ResizeMode.ResizeToContents),
            (ADDRESS, QHeaderView.ResizeMode.ResizeToContents),
            (SOURCE, QHeaderView.ResizeMode.ResizeToContents),
        ):
            header.setSectionResizeMode(column, mode)
        header.resizeSection(PLOT, 64)
        header.resizeSection(EXPRESSION, 220)
        delete = QShortcut(QKeySequence(QKeySequence.StandardKey.Delete), self.table)
        delete.setContext(Qt.ShortcutContext.WidgetShortcut)
        delete.activated.connect(self._remove_selected)
        self.table.selectionModel().selectionChanged.connect(lambda *_: self._sync_remove())
        self.items_stack.addWidget(self.table)
        layout.addWidget(self.items_stack, 1)
        return frame

    def _build_chart(self) -> QWidget:
        frame, layout = card(margins=(16, 12, 16, 12), spacing=8)
        frame.setMinimumHeight(210)
        head = QHBoxLayout()
        head.setSpacing(10)
        head.addWidget(label("曲线", "title"))
        self.mode = Segmented(["随时间", "数组波形"])
        self.mode.setToolTip("随时间：勾选的数值随采样时间的变化；数组波形：一个数组最新一次采样的各元素")
        self.mode.changed.connect(self._mode_changed)
        head.addWidget(self.mode)
        self.window_combo = combo()
        self.window_combo.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToContents)
        for seconds, text in WINDOWS:
            self.window_combo.addItem(text, seconds)
        self.window_combo.setCurrentIndex(self.window_combo.findData(DEFAULT_WINDOW))
        self.window_combo.setToolTip("显示最近多长时间的曲线；“全部”显示缓存中的全部采样")
        self.window_combo.currentIndexChanged.connect(self._window_changed)
        head.addWidget(self.window_combo)
        self.wave_combo = combo(elide=True)
        self.wave_combo.setMinimumContentsLength(16)
        self.wave_combo.setToolTip("要显示波形的数组")
        self.wave_combo.currentIndexChanged.connect(self._wave_chosen)
        self.wave_combo.hide()
        head.addWidget(self.wave_combo)
        head.addStretch(1)
        layout.addLayout(head)
        self.chart_note = ElidedLabel("", "muted", Qt.TextElideMode.ElideRight)
        self.chart_note.setMinimumWidth(0)
        self.chart_note.hide()
        layout.addWidget(self.chart_note)
        self.history_note = label("", "hint", wrap=True)
        self.history_note.hide()
        layout.addWidget(self.history_note)
        self.chart = WatchChart()
        self.chart.setMinimumHeight(140)
        layout.addWidget(self.chart, 1)
        return frame

    def _build_panel(self) -> QFrame:
        panel = QFrame()
        panel.setProperty("card", True)
        panel.setFixedWidth(PANEL_WIDTH)
        outer = QVBoxLayout(panel)
        outer.setContentsMargins(1, 1, 1, 1)
        area = QScrollArea()
        area.setWidgetResizable(True)
        area.setFrameShape(QFrame.Shape.NoFrame)
        area.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        body = QWidget()
        body.setObjectName("watchPanelBody")
        layout = QVBoxLayout(body)
        layout.setContentsMargins(18, 16, 16, 16)
        layout.setSpacing(10)

        layout.addWidget(label("固件 ELF", "section"))
        elf_row = QHBoxLayout()
        elf_row.setSpacing(6)
        self.elf_edit = FileDropEdit(ELF_SUFFIXES)
        self.elf_edit.setPlaceholderText("拖入或选择 ELF / AXF / OUT")
        self.elf_edit.editingFinished.connect(lambda: self._elf_path_set(self.elf_edit.text()))
        self.elf_edit.file_dropped.connect(self._elf_path_set)
        elf_row.addWidget(self.elf_edit, 1)
        elf_row.addWidget(button("选择…", self._choose_elf))
        self.reload_button = button(
            callback=lambda: self._load_elf(self.elf_edit.text()),
            variant="ghost",
            icon_name="refresh",
            tooltip="重新读取 ELF（固件重新编译后）",
        )
        elf_row.addWidget(self.reload_button)
        layout.addLayout(elf_row)
        self.use_program = button(
            "使用烧录页的固件", self._use_program_file, variant="ghost", icon_name="download"
        )
        self.use_rtt = button("使用 RTT 页的 ELF", self._use_rtt_elf, variant="ghost", icon_name="terminal")
        for widget in (self.use_program, self.use_rtt):
            widget.hide()
            layout.addWidget(widget, 0, Qt.AlignmentFlag.AlignLeft)
        self.elf_status = label("", "muted", wrap=True)
        layout.addWidget(self.elf_status)
        layout.addWidget(divider())

        layout.addWidget(label("采样", "section"))
        grid = QGridLayout()
        grid.setHorizontalSpacing(8)
        grid.setVerticalSpacing(8)
        self.interval = line_edit(str(DEFAULT_INTERVAL), mono=True, width=96)
        self.interval.setToolTip(f"{MIN_INTERVAL}–{MAX_INTERVAL} ms；开始采样时生效")
        self.interval.textChanged.connect(lambda _: self._check_interval())
        self.history_combo = combo(editable=True)
        self.history_combo.setMinimumContentsLength(9)
        for count in HISTORY_CHOICES:
            self.history_combo.addItem(f"{count:,}", count)
        self.history_combo.setCurrentIndex(self.history_combo.findData(DEFAULT_HISTORY))
        self.history_combo.setToolTip(
            f"界面最多保留多少个采样（{MIN_HISTORY:,}–{MAX_HISTORY:,}）；记录文件不受这个限制"
        )
        self.history_combo.lineEdit().editingFinished.connect(self._history_edited)
        self.history_combo.activated.connect(lambda _: self._history_edited())
        for row, (name, field_, unit) in enumerate(
            (("周期", self.interval, "ms"), ("显示历史", self.history_combo, "个采样"))
        ):
            grid.addWidget(label(name, "field"), row, 0)
            line = QHBoxLayout()
            line.setSpacing(6)
            line.addWidget(field_)
            line.addWidget(label(unit, "muted"))
            line.addStretch(1)
            grid.addLayout(line, row, 1)
        grid.setColumnStretch(1, 1)
        layout.addLayout(grid)
        self.stats = label("", "muted", wrap=True)
        layout.addWidget(self.stats)
        layout.addWidget(divider())

        layout.addWidget(label("记录", "section"))
        folder = QHBoxLayout()
        folder.setSpacing(6)
        self.record_dir_label = ElidedLabel("", "secondary")
        folder.addWidget(self.record_dir_label, 1)
        folder.addWidget(button("更改…", self._choose_record_dir, tooltip="选择保存记录的目录"))
        folder.addWidget(
            button(
                callback=self._open_record_dir, variant="ghost", icon_name="folder", tooltip="打开记录目录"
            )
        )
        layout.addLayout(folder)
        self.record_status = label("", "muted", wrap=True)
        self.record_status.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        layout.addWidget(self.record_status)
        layout.addStretch(1)
        area.setWidget(body)
        outer.addWidget(area)
        self.record_dir_label.setText(self._record_dir)
        return panel

    # --- ELF -------------------------------------------------------------------------------------

    def set_program_file(self, path: str) -> None:
        """The program page's firmware; an ELF there can name the variables too."""
        self._program_file = path or ""
        self._sync_elf_shortcuts()

    def set_rtt_elf(self, path: str) -> None:
        self._rtt_elf = path or ""
        self._sync_elf_shortcuts()

    def _sync_elf_shortcuts(self) -> None:
        current = native_path(self.elf_edit.text().strip())
        program = native_path(self._program_file)
        rtt = native_path(self._rtt_elf)
        show_program = program.lower().endswith(ELF_SUFFIXES) and program != current
        self.use_program.setVisible(show_program)
        self.use_program.setToolTip(program if show_program else "")
        show_rtt = rtt.lower().endswith(ELF_SUFFIXES) and rtt != current and rtt != program
        self.use_rtt.setVisible(show_rtt)
        self.use_rtt.setToolTip(rtt if show_rtt else "")

    def _use_program_file(self) -> None:
        self.set_elf(self._program_file)

    def _use_rtt_elf(self) -> None:
        self.set_elf(self._rtt_elf)

    def _choose_elf(self) -> None:
        path, _ = QFileDialog.getOpenFileName(
            self, "选择固件的 ELF", self.elf_edit.text(), "ELF 文件 (*.elf *.axf *.out);;所有文件 (*)"
        )
        if path:
            self.set_elf(path)

    def set_elf(self, path: str) -> None:
        self.elf_edit.setText(native_path(path))
        self._elf_path_set(self.elf_edit.text())

    def elf_path(self) -> str:
        return native_path(self.elf_edit.text().strip())

    def _elf_path_set(self, path: str) -> None:
        path = native_path(path.strip())
        self._sync_elf_shortcuts()
        if path == self._elf_wanted and self._elf_note != "failed":
            return  # Editing ended without a change.
        self._load_elf(path)

    def _load_elf(self, path: str) -> None:
        path = native_path(path.strip())
        self._elf_token += 1
        token = self._elf_token
        self._elf_wanted = path
        self._elf_problem = self._scan_problem = ""
        if not path:
            self.elf = None
            self._elf_note = ""
            self.model.symbolize = None
            self._show_elf()
            self._rows_changed()
            return
        self._elf_note = "loading"
        self._show_elf()
        self.loader.run(
            load_elf,
            path,
            done=lambda elf: self._elf_loaded(token, elf),
            failed=lambda message, _code: self._elf_failed(token, message),
        )

    def _elf_loaded(self, token: int, elf) -> None:
        if token != self._elf_token:
            return
        self.elf = elf
        self.model.symbolize = elf.symbolize
        full = elf.stage == "full" or not elf.has_dwarf
        self._elf_note = "" if full else "scanning"
        self._resolve_rows(final=full)
        self._show_elf()
        if not full:
            self.loader.run(
                elf.scan_full,
                done=lambda _: self._elf_scanned(token),
                failed=lambda message, _code: self._elf_failed(token, message, scanning=True),
            )
        if self.search.hasFocus() and self.search.text().strip():
            self._search()

    def _elf_scanned(self, token: int) -> None:
        if token != self._elf_token:
            return
        self._elf_note = ""
        self._resolve_rows(final=True)
        self._show_elf()

    def _elf_failed(self, token: int, message: str, scanning: bool = False) -> None:
        if token != self._elf_token:
            return
        if scanning:  # The quick index stays usable.
            self._elf_note = ""
            self._scan_problem = message
        else:
            self.elf = None
            self.model.symbolize = None
            self._elf_note = "failed"
            self._elf_problem = message
        self._resolve_rows(final=True)
        self._show_elf()

    def _show_elf(self) -> None:
        note, elf = self._elf_note, self.elf
        if note == "loading":
            text = "正在读取 ELF，建立符号索引…"
        elif note == "failed":
            text = f"无法使用这个 ELF：{self._elf_problem}"
        elif elf is None:
            text = "加载 ELF 后可以按名字搜索变量、查看类型；不加载时可以按地址添加。"
        else:
            summary = elf.summary()
            dwarf = summary.get("dwarf")
            parts = [f"{elf.name} · {summary['variables']:,} 个变量"]
            parts.append(
                f"DWARF {dwarf['version']}" if dwarf else "没有调试信息：只能按符号表添加，类型需要手选"
            )
            if note == "scanning":
                parts.append("正在扫描函数内的静态变量…")
            elif self._scan_problem:
                parts.append(f"函数内的静态变量扫描失败：{self._scan_problem}")
            text = " · ".join(parts)
        self.elf_status.setText(text)
        set_prop(self.elf_status, "role", "danger" if note == "failed" else "muted")
        self.search.setEnabled(elf is not None)
        self.add_button.setEnabled(elf is not None)
        self.search.setPlaceholderText(
            "搜索变量，或输入表达式后回车，例如 g_state.mode、g_samples[3]"
            if elf is not None
            else "先在右侧加载 ELF；不需要 ELF 时可以按地址添加"
        )
        self._sync_elf_shortcuts()

    # --- adding and removing ---------------------------------------------------------------------

    def _new_row(self, spec: dict, item: dict | None = None, **extra) -> Row:
        self._uid += 1
        sha = self.elf.sha256 if self.elf is not None and item is not None else ""
        return Row(self._uid, dict(spec), item, sha=sha, **extra)

    def _note(self, text: str, level: str = "hint") -> None:
        """A line under the search box. What was added goes after a few seconds, giving the table its
        row back; an error stays until the next action."""
        self.add_note.setText(text)
        set_prop(self.add_note, "role", "danger" if level == "error" else "hint")
        self.add_note.setVisible(bool(text))
        if text and level != "error":
            self._note_timer.start()
        else:
            self._note_timer.stop()

    def add_expression(self, text: str) -> int:
        """Resolve ``text`` and add its leaves (a struct gives its members); returns how many were added."""
        text = (text or "").strip()
        if not text:
            return 0
        if self.elf is None:
            self._note("请先加载 ELF；不用 ELF 时可以按地址添加。", "error")
            return 0
        room = core.MAX_ITEMS - len(self.model.rows)
        if room <= 0:
            self._note(f"一次最多观察 {core.MAX_ITEMS} 项，请先删除一些。", "error")
            return 0
        try:
            items, total = core.expand(self.elf, text, limit=room)
        except ToolError as exc:
            self._note(str(exc), "error")
            return 0
        if not items:
            self._note(f"{text} 没有可以读取的内容（长度为 0）。", "error")
            return 0
        known = {row.item["expression"] for row in self.model.rows if row.item is not None}
        fresh = [item for item in items if item["expression"] not in known]
        rows = [self._new_row({"expression": item["expression"]}, item) for item in fresh]
        self.model.append(rows)
        self.search.clear()
        self.search_model.clear()
        self.completer.popup().hide()
        notes = []
        if len(items) > 1 or total > len(items):
            notes.append(f"{text} 展开为 {total} 项，添加了 {len(fresh)} 项")
        elif fresh:
            notes.append(f"已添加 {fresh[0]['expression']}")
        if len(fresh) < len(items):
            notes.append(f"{len(items) - len(fresh)} 项已在列表中")
        if total > len(items):
            notes.append(
                f"超过 {core.MAX_ITEMS} 项的上限，其余没有添加；可以输入具体成员，例如 {text}.成员名"
            )
        self._note("；".join(notes) + "。")
        self._rows_changed()
        if rows:
            self.table.scrollToBottom()
        return len(rows)

    def _open_manual(self) -> None:
        self.form.open_new(self.manual_button)

    def _form_submitted(self, values: dict) -> None:
        uid = self.form.uid
        try:
            if uid is None:
                item = core.manual_item(values["address"], values["kind"], values["count"], values["endian"])
            else:
                row = self.model.row(uid)
                if row is None or row.item is None:
                    self.form.hide()
                    return
                item = core.retype(row.item, values["kind"], values["count"], values["endian"])
            self._check_region(item)
        except ToolError as exc:
            self.form.show_error(str(exc))
            return
        self.form.hide()
        spec = {"kind": values["kind"], "count": values["count"], "endian": values["endian"]}
        if uid is None:
            if len(self.model.rows) >= core.MAX_ITEMS:
                self._note(f"一次最多观察 {core.MAX_ITEMS} 项，请先删除一些。", "error")
                return
            row = self._new_row({"address": hex_address(item["address"]), **spec}, item)
            self.model.append([row])
            self._note(f"已添加 {item['expression']}（{type_text(item)}）。")
            self.table.scrollToBottom()
        else:
            row = self.model.row(uid)
            row.item, row.error, row.read, row.value = item, "", False, None
            if row.spec.get("expression"):
                row.spec = {"expression": row.spec["expression"], **spec}
            else:
                row.spec = {"address": hex_address(item["address"]), **spec}
            if not scalar_numeric(item):
                row.plot, row.slot = False, None
            self.model.changed(uid)
        self._rows_changed()

    def _check_region(self, item: dict) -> None:
        """A manual address must lie in one RAM or Flash region, when the memory map is known."""
        if not self._regions:
            return
        start, end = item["address"], item["address"] + item["size"]
        for region in self._regions:
            low = int(region.get("start", 0))
            if low <= start and end <= low + int(region.get("length", 0)):
                if region.get("kind") in {"ram", "flash"}:
                    return
                break
        raise ToolError(
            f"{hex_address(start)}（{item['size']} 字节）不在内存图的 RAM 或 Flash 内；"
            "外设寄存器的读取可能有副作用，不在这里采样"
        )

    def set_regions(self, regions: list[dict]) -> None:
        self._regions = [region for region in regions or [] if isinstance(region, dict)]

    def _selected_uids(self) -> list[int]:
        rows = sorted({index.row() for index in self.table.selectionModel().selectedRows()})
        return [self.model.rows[row].uid for row in rows if row < len(self.model.rows)]

    def _remove_selected(self) -> None:
        self.remove_rows(self._selected_uids())

    def remove_rows(self, uids: list[int]) -> None:
        if not uids:
            return
        self.model.remove(set(uids))
        if self._wave_uid in uids:
            self._wave_uid = None
        self._note("")
        self._rows_changed()

    def _sync_remove(self) -> None:
        self.remove_button.setEnabled(bool(self.table.selectionModel().selectedRows()))

    def _hex_toggled(self, on: bool) -> None:
        self.model.hex_mode = on
        self.model.changed(columns=(VALUE, VALUE))

    def _context_menu(self, position) -> None:
        index = self.table.indexAt(position)
        if not index.isValid():
            return
        if not self.table.selectionModel().isRowSelected(index.row(), QModelIndex()):
            self.table.selectRow(index.row())
        row = self.model.rows[index.row()]
        menu = QMenu(self)
        if row.item is not None:
            menu.addAction(
                "复制当前值", lambda: QApplication.clipboard().setText(self.model.value_text(row, 1 << 20))
            )
            menu.addAction("复制表达式", lambda: QApplication.clipboard().setText(row.name))
            menu.addAction(
                "复制地址", lambda: QApplication.clipboard().setText(hex_address(row.item["address"]))
            )
            menu.addSeparator()
            if numeric_array(row.item):
                menu.addAction("查看波形", lambda: self.show_wave(row.uid))
                menu.addAction("添加单个元素…", lambda: self._add_element(row.uid))
            if row.item["source"].get("kind") in {"symtab", "manual"}:
                menu.addAction("选择读取类型…", lambda: self._retype(row.uid))
            menu.addSeparator()
        else:
            menu.addAction("复制表达式", lambda: QApplication.clipboard().setText(row.name))
        count = len(self._selected_uids())
        menu.addAction(f"删除 {count} 项" if count > 1 else "删除", self._remove_selected)
        menu.exec(self.table.viewport().mapToGlobal(position))

    def _retype(self, uid: int) -> None:
        row = self.model.row(uid)
        if row is not None and row.item is not None:
            self.form.open_retype(self.manual_button, uid, row.item)

    def _add_element(self, uid: int) -> None:
        row = self.model.row(uid)
        if row is None or not numeric_array(row.item):
            return
        info = row.item["type"]
        index, ok = QInputDialog.getInt(
            self, "添加单个元素", f"{row.name} 的下标（0–{info['count'] - 1}）：", 0, 0, info["count"] - 1
        )
        if not ok:
            return
        if row.item["source"].get("kind") in {"manual", "symtab"}:  # No type tree to index into.
            element = info["element"]
            if element["kind"] == "array":
                self._note("多维数组请输入表达式添加，例如 a[1][2]。", "error")
                return
            address = row.item["address"] + index * element["size"]
            item = core.manual_item(address, element["kind"], 1, row.item.get("endian", "little"))
            new = self._new_row(
                {
                    "address": hex_address(address),
                    "kind": element["kind"],
                    "count": 1,
                    "endian": item["endian"],
                },
                item,
            )
            self.model.append([new])
            self._note(f"已添加 {item['expression']}（{row.name}[{index}]）。")
            self._rows_changed()
        else:
            self.add_expression(f"{row.name}[{index}]")

    # --- search ----------------------------------------------------------------------------------

    def _search(self) -> None:
        text = self.search.text().strip()
        self.search_model.clear()
        if not text or self.elf is None:
            return
        for hit in self.elf.search(text, SEARCH_LIMIT):
            if hit["kind"] == "function":
                continue
            what = hit.get("type") or "没有类型信息"
            where = f"{hit['file']}:{hit['line']}" if hit.get("file") and hit.get("line") else ""
            entry = QStandardItem("    ".join(part for part in (hit["name"], what, where) if part))
            entry.setData(hit["name"], Qt.ItemDataRole.UserRole)
            scope = {"global": "全局", "file": "文件内 static", "function": "函数内 static"}.get(
                hit["scope"], ""
            )
            entry.setToolTip(
                f"{hit['name']}\n{what} · {hit['size']} 字节 · {hex_address(hit['address'])} · {scope}"
            )
            self.search_model.appendRow(entry)
        if self.search_model.rowCount() and self.search.hasFocus():
            self.completer.complete()

    def _search_entered(self, text: str) -> None:
        """Return in the search box, or a search result chosen. The text is added once the key press or
        click is over: Return on a highlighted result gives both signals, and the completer puts the
        result into the box after its own signal, which would undo clearing it."""
        if self._entered is None:
            QTimer.singleShot(0, self, self._add_entered)
        self._entered = text

    def _add_entered(self) -> None:
        text, self._entered = self._entered, None
        if text:
            self.add_expression(text)

    # --- rows changed ----------------------------------------------------------------------------

    def _rows_changed(self) -> None:
        rows = self.model.rows
        resolved = [row for row in rows if row.item is not None]
        size = sum(row.item["size"] for row in resolved)
        self.count_label.setText(
            f"{len(rows)} / {core.MAX_ITEMS} 项 · {size:,} / {core.MAX_TOTAL_BYTES:,} 字节" if rows else ""
        )
        self.empty_items.setText(
            "还没有观察项。在上方搜索变量或输入表达式，也可以按地址添加。"
            if self.elf is not None
            else "还没有观察项。先在右侧加载固件的 ELF，再按名字搜索；也可以直接按地址添加。"
        )
        self.items_stack.setCurrentIndex(1 if rows else 0)
        self._sync_remove()
        for row in rows:
            if row.plot and row.item is not None and not scalar_numeric(row.item):
                row.plot, row.slot = False, None
        self._sync_series()
        self._sync_wave_choices()
        self._sync_actions()
        self._show_state()
        self._mark()

    def _plot_toggled(self, uid: int, on: bool) -> None:
        row = self.model.row(uid)
        if row is None or not scalar_numeric(row.item) or row.plot == on:
            return
        if on:
            used = {other.slot for other in self.model.rows if other.plot}
            free = [slot for slot in range(MAX_SERIES) if slot not in used]
            if not free:
                self._note(f"最多同时画 {MAX_SERIES} 条曲线；先取消勾选一条。", "error")
                return
            row.plot, row.slot = True, free[0]
            if self.mode.currentIndex() != 0:
                self.mode.setCurrentIndex(0)
        else:
            row.plot, row.slot = False, None
        self.model.changed(uid, (PLOT, PLOT))
        self._sync_series()
        self._mark()

    def _sync_series(self) -> None:
        entries = [
            (row.uid, row.name, row.slot, whole_numbers(row.item))
            for row in sorted(
                (r for r in self.model.rows if r.plot and r.item is not None), key=lambda r: r.slot
            )
        ]
        self.chart.set_series(entries)

    def _sync_wave_choices(self) -> None:
        arrays = [row for row in self.model.rows if numeric_array(row.item)]
        if self._wave_uid not in {row.uid for row in arrays}:
            self._wave_uid = arrays[0].uid if arrays else None
        self.wave_combo.blockSignals(True)
        self.wave_combo.clear()
        for row in arrays:
            self.wave_combo.addItem(f"{row.name}  ·  {type_text(row.item)}", row.uid)
        self.wave_combo.setCurrentIndex(self.wave_combo.findData(self._wave_uid) if arrays else -1)
        self.wave_combo.setEnabled(bool(arrays))
        self.wave_combo.blockSignals(False)

    def show_wave(self, uid: int) -> None:
        self._wave_uid = uid
        self._sync_wave_choices()
        self.mode.setCurrentIndex(1)
        self._mark()

    def _wave_chosen(self, index: int) -> None:
        self._wave_uid = self.wave_combo.itemData(index) if index >= 0 else None
        self._mark()

    def _mode_changed(self, index: int) -> None:
        wave = index == 1
        self.window_combo.setVisible(not wave)
        self.wave_combo.setVisible(wave)
        self.chart.set_mode("wave" if wave else "time")
        self._mark()

    def _window_changed(self, _index: int) -> None:
        self.chart.set_window(float(self.window_combo.currentData() or 0.0))
        self._mark()

    # --- resolving against the ELF ---------------------------------------------------------------

    def _resolve_spec(self, spec: dict) -> dict:
        if "address" in spec:
            return core.manual_item(
                spec["address"], spec.get("kind", "u32"), spec.get("count", 1), spec.get("endian", "little")
            )
        if self.elf is None:
            raise ToolError("需要 ELF 才能解析")
        item = core.resolve(self.elf, spec["expression"])
        if item["type"]["kind"] in core.RECORD_KINDS:
            raise ToolError(f"{spec['expression']} 现在是结构体或联合体，请删除后重新添加")
        if "kind" in spec:
            item = core.retype(item, spec["kind"], spec.get("count", 1), spec.get("endian"))
        return item

    def _resolve_rows(self, final: bool) -> None:
        """Resolve rows waiting for this ELF, and items of another build again; mark what fails."""
        sha = self.elf.sha256 if self.elf is not None else ""
        for row in self.model.rows:
            if "address" in row.spec:
                continue
            if row.item is not None and (not sha or row.sha == sha):
                continue
            try:
                if row.item is not None and self.elf is not None:
                    item = core.refresh(self.elf, row.item)
                    if item["type"]["kind"] in core.RECORD_KINDS:
                        raise ToolError(f"{row.name} 现在是结构体或联合体，请删除后重新添加")
                    if item["type"]["kind"] == "bytes" and row.spec.get("kind", "bytes") != "bytes":
                        row.spec = {"expression": row.spec["expression"]}  # The symbol changed size.
                else:
                    item = self._resolve_spec(row.spec)
            except ToolError as exc:
                if not final and exc.code == core.NOT_FOUND:
                    row.pending = True
                    continue
                if self.elf is None and not final:
                    row.pending = True
                    continue
                row.item, row.pending, row.error = None, False, str(exc)
                row.plot, row.slot = False, None
                continue
            if row.item is None or item != row.item:
                row.read, row.value = False, None
            row.item, row.pending, row.error, row.sha = item, False, "", sha
        self.model.changed()
        self._rows_changed()

    def failed_rows(self) -> list[Row]:
        return [row for row in self.model.rows if row.error]

    # --- sampling --------------------------------------------------------------------------------

    def interval_ms(self) -> int:
        value = number(self.interval.text(), "采样周期")
        if not MIN_INTERVAL <= value <= MAX_INTERVAL:
            raise ToolError(f"采样周期须在 {MIN_INTERVAL}–{MAX_INTERVAL} ms 之间")
        return value

    def _check_interval(self) -> None:
        try:
            self.interval_ms()
        except ToolError as exc:
            set_prop(self.interval, "invalid", True)
            self.interval.setToolTip(str(exc))
        else:
            set_prop(self.interval, "invalid", False)
            self.interval.setToolTip(f"{MIN_INTERVAL}–{MAX_INTERVAL} ms；开始采样时生效")

    def start_params(self) -> dict:
        """``watch_start`` for the rows that resolved; remembers them for the stream that starts."""
        rows = [row for row in self.model.rows if row.item is not None]
        if not rows:
            if self.model.rows:
                raise ToolError("没有可以读取的观察项：标红的行解析失败，请删除或重新加载 ELF")
            raise ToolError("请先添加要观察的变量")
        items = [row.item for row in rows]
        core.check_items(items)
        params = {"interval_ms": self.interval_ms(), "ranges": core.ranges(items)}
        self._starting = [(row.uid, row.item) for row in rows]
        return params

    def start_failed(self) -> None:
        self._starting = None

    @property
    def active(self) -> bool:
        return (
            self.stream is not None and not self.stream.ended and self.snapshot.get("state") in ACTIVE_STATES
        )

    def dirty(self) -> bool:
        """Whether the rows are no longer what the active watch reads."""
        if not self.active:
            return False
        wanted = [(row.uid, id(row.item)) for row in self.model.rows if row.item is not None]
        return wanted != [(uid, id(item)) for uid, item in self.stream.items]

    def set_actions(self, *, start: bool, control: bool) -> None:
        """From the window: whether a watch may start (worker free, capability present) and whether
        pause, resume and stop may be sent."""
        self._allowed = {"start": start, "control": control}
        self._sync_actions()

    def set_supported(self, supported: bool) -> None:
        """False when the connected worker has no ``watch``: everything but sampling works."""
        if supported != self._supported:
            self._supported = supported
            self._sync_actions()
            self._show_state()

    def _sync_actions(self) -> None:
        active = self.active
        usable = any(row.item is not None for row in self.model.rows)
        dirty = self.dirty()
        self.start_button.setVisible(not active or dirty)
        self.start_button.setText("按新列表重新开始" if active else "开始采样")
        self.start_button.setEnabled(self._allowed["start"] and usable and self._supported)
        if not self._supported:
            self.start_button.setToolTip("当前后端不支持变量采样")
        elif active:
            self.start_button.setToolTip("观察项有变化：以新的列表重新开始采样，曲线从头开始")
        else:
            self.start_button.setToolTip("未连接时先以附加方式连接：不复位、不暂停目标")
        self.stop_button.setVisible(active)
        self.stop_button.setEnabled(self._allowed["control"])
        self.pause_button.setVisible(active)
        resuming = self.snapshot.get("state") in {"paused", "error"}
        operation = (self.snapshot.get("state"), self.snapshot.get("reason")) == ("paused", "operation")
        self.pause_button.setEnabled(self._allowed["control"] and not operation)
        text = "继续" if resuming else "暂停"
        if self.pause_button.text() != text:
            self.pause_button.setText(text)
            glyph = "play" if resuming else "pause"
            icons.rebind(self.pause_button, glyph, icons.CONTROL_ROLES[glyph])
        self.pause_button.setToolTip(
            "重新开始读取；不会让目标 CPU 运行" if resuming else "暂停读取，目标 CPU 照常运行；数值和曲线保留"
        )

    def _pause_or_resume(self) -> None:
        if self.snapshot.get("state") in {"paused", "error"}:
            self.resume_requested.emit()
        else:
            self.pause_requested.emit()

    def apply_status(self, status: dict) -> None:
        """A command's answer: the state of the watch."""
        if self.stream is not None and status.get("stream_id") == self.stream.id:
            self._set_snapshot(status)

    def handle_event(self, event: dict) -> None:
        kind = event.get("event")
        if kind == "watch_state":
            self._on_state(event)
        elif kind == "watch_data" and self.stream is not None and event.get("stream_id") == self.stream.id:
            self._take(event)

    def _on_state(self, event: dict) -> None:
        stream_id = event.get("stream_id", "")
        state, reason = event.get("state"), event.get("reason", "")
        if self.stream is None or stream_id != self.stream.id:
            if not (state == "running" and reason == "started" and self._starting is not None):
                return  # A watch that has ended already.
            self._begin(stream_id, event)
        self._set_snapshot(event)
        if state == "stopped":
            if self._state_banner:
                self.clear_banner()
            self._end(reason)
        elif state == "paused" and reason == "target_written":
            self._target_written()
        elif state == "paused" and reason == "operation_failed":
            self._state_message(
                "warning",
                "采样保持暂停",
                "前台任务失败或被取消。确认目标状态后可以继续采样。",
                ("继续采样", self.resume_requested.emit),
            )
        elif state == "error":
            body = (
                event.get("error", "")
                + "。地址可能已无法访问（如进入低功耗）；可以重试，或停止后检查观察项。"
            )
            self._state_message("error", "读取失败，采样已停下", body, ("重试", self.resume_requested.emit))
        elif state == "running" and self._state_banner:
            self.clear_banner()

    def _set_snapshot(self, data: dict) -> None:
        keys = (
            "stream_id",
            "state",
            "reason",
            "interval_ms",
            "ranges",
            "bytes",
            "samples",
            "missed",
            "started",
            "last_t",
        )
        snapshot = {key: data[key] for key in keys if key in data}
        for key in ("error", "details"):
            if data.get(key):
                snapshot[key] = data[key]
        self.snapshot = snapshot
        self._show_state()
        self._sync_actions()

    def _begin(self, stream_id: str, event: dict) -> None:
        items, self._starting = self._starting, None
        scalars = [(index, uid, item) for index, (uid, item) in enumerate(items) if scalar_numeric(item)]
        self.stream = Stream(
            stream_id, items, str(event.get("started", "")), int(event.get("interval_ms") or 0), scalars
        )
        self.history = History([uid for _, uid, _ in scalars], self._history_size)
        for row in self.model.rows:
            row.read, row.value = False, None
        self.model.changed(columns=(VALUE, VALUE))
        if self._state_banner:
            self.clear_banner()
        if self.record_button.isChecked():
            self._start_record()
        self._mark()

    def _end(self, reason: str) -> None:
        if self.stream is None or self.stream.ended:
            return
        self.stream.ended = True
        self._stop_record(reason)
        self._mark()

    def worker_stopped(self) -> None:
        """The worker process ended: so did its watch."""
        self._starting = None
        if self.active:
            self.snapshot = {**self.snapshot, "state": "stopped", "reason": "worker_exited"}
            self._end("worker_exited")
        self._show_state()
        self._sync_actions()

    def _take(self, event: dict) -> None:
        """Decode a batch of samples: every one for the history, the last one for the table."""
        stream = self.stream
        samples = event.get("samples") or []
        if not samples:
            return
        items = [item for _, item in stream.items]
        history = self.history
        for sample in samples:
            try:
                parts = core.split(items, base64.b64decode(sample["data"]))
            except (KeyError, TypeError, ValueError, binascii.Error):
                continue
            numbers = {}
            for index, uid, item in stream.scalars:
                try:
                    numbers[uid] = core.numeric(item, core.decode(item, parts[index]))
                except Exception:  # Too few bytes, a value the type does not describe.
                    numbers[uid] = None
            history.append(float(sample.get("t", 0.0)), numbers)
        last = samples[-1]
        try:
            parts = core.split(items, base64.b64decode(last["data"]))
        except (KeyError, TypeError, ValueError, binascii.Error):
            parts = []
        for (uid, item), part in zip(stream.items, parts):
            row = self.model.row(uid)
            if row is None:
                continue
            try:
                row.value, row.read = core.decode(item, part), True
            except Exception:
                row.value, row.read = None, False
        stream.last = {key: last.get(key) for key in ("seq", "t", "cpu", "span_ms")}
        self.snapshot["samples"] = int(last.get("seq", 0)) + 1
        self.snapshot["missed"] = int(event.get("missed", self.snapshot.get("missed", 0)))
        holder = self._record
        if holder is not None and holder["stream"] == stream.id:
            self.writer.run(
                _write_record,
                holder,
                samples,
                done=lambda rows, held=holder: self._record_wrote(held, rows),
                failed=lambda message, _code, held=holder: self._record_failed(held, message),
            )
        self._mark()

    # --- showing ---------------------------------------------------------------------------------

    def _mark(self) -> None:
        """New data or rows: redraw soon, at most every REFRESH_MS (slower when drawing is slow)."""
        self._drawn = False
        if not self._refresh_timer.isActive():
            self._refresh_timer.start(max(REFRESH_MS, int(self._render_ms * 4)))

    def showEvent(self, event) -> None:  # noqa: N802
        super().showEvent(event)
        if not self._drawn:
            self._refresh()

    def resizeEvent(self, event) -> None:  # noqa: N802
        super().resizeEvent(event)
        narrow = event.size().width() < NARROW_WIDTH
        if narrow != self._narrow:  # The table and the curves keep their room.
            self._narrow = narrow
            self._show_panel(self._panel_wanted and not narrow)

    def _panel_toggled(self, on: bool) -> None:
        self._panel_wanted = on
        self.panel.setVisible(on)

    def _show_panel(self, on: bool) -> None:
        """Show or hide the panel without changing the operator's choice."""
        self.panel_button.blockSignals(True)
        self.panel_button.setChecked(on)
        self.panel_button.blockSignals(False)
        self.panel.setVisible(on)

    def _refresh(self) -> None:
        began = time.perf_counter()
        self.model.changed(columns=(VALUE, VALUE))
        self._show_stats()
        self._show_state()
        self._show_record()
        if self.isVisible():
            self._draw()
            self._drawn = True
        self._render_ms = (time.perf_counter() - began) * 1000

    def _draw(self) -> None:
        chart = self.chart
        stream = self.stream
        if self.mode.currentIndex() == 1:
            row = self.model.row(self._wave_uid) if self._wave_uid is not None else None
            if row is None:
                chart.set_empty("观察项中没有数值数组。数组可以在这里显示最新一次采样的波形（值–下标）。")
            elif not row.read:
                chart.set_empty(f"开始采样后在这里显示 {row.name} 的波形。")
            else:
                chart.set_empty("")
                chart.show_wave(row.name, core.numeric(row.item, row.value), whole_numbers(row.item))
        else:
            plotted = [row for row in self.model.rows if row.plot]
            if not plotted:
                numeric = any(scalar_numeric(row.item) for row in self.model.rows)
                chart.set_empty(
                    "勾选观察项的“曲线”列，在这里画出它随时间的变化。"
                    if numeric
                    else "添加数值类型的观察项（整数、浮点、枚举、布尔、位域）后可以画曲线。"
                )
            elif stream is None or not len(self.history):
                chart.set_empty("开始采样后在这里画出曲线。")
            else:
                chart.set_empty("")
                chart.show_time(self.history)
        self._show_notes()

    def _show_notes(self) -> None:
        stream = self.stream
        last = stream.last if stream is not None else None
        text = ""
        if last is not None:
            several = len(stream.items) > 1 or any(item["size"] > 4 for _, item in stream.items)
            if last.get("cpu") == "HALTED":
                text = "CPU 暂停时采样：各项是同一时刻的值"
            elif several:
                text = f"运行中采样，各项不是同一时刻读取（本次 {float(last.get('span_ms') or 0):.1f} ms）"
        self.chart_note.setText(text)
        self.chart_note.setVisible(bool(text))
        dropped = self.history.dropped if stream is not None else 0
        if dropped:
            recorded = stream.recorded or self._record is not None
            where = "完整数据见记录文件" if recorded else "需要完整数据请开启记录"
            note = f"显示缓存已满，只保留最近 {self.history.capacity:,} 个采样；{where}"
        else:
            note = ""
        self.history_note.setText(note)
        self.history_note.setVisible(bool(note))

    def _show_stats(self) -> None:
        stream = self.stream
        if stream is None:
            self.stats.setText("开始采样后在这里显示采样数、跳过的周期和每次读取的用时。")
            return
        parts = [
            f"采样 {int(self.snapshot.get('samples', 0)):,}",
            f"跳过 {int(self.snapshot.get('missed', 0)):,}",
        ]
        if stream.last:
            parts.append(f"读取 {float(stream.last.get('span_ms') or 0):.1f} ms")
            cpu = str(stream.last.get("cpu") or "")
            if cpu:
                parts.append(f"CPU {CPU_TEXT.get(cpu, cpu)}")
        text = " · ".join(parts)
        text += f"\n周期 {stream.interval_ms} ms · {len(stream.items)} 项 · 显示 {len(self.history):,} 个采样"
        self.stats.setText(text)

    def _show_state(self) -> None:
        title, level = state_text(self.snapshot)
        self.state_title.setText(title)
        self.state_dot.set_level(level)
        detail = []
        if self.active:
            snapshot = self.snapshot
            detail.append(f"{snapshot.get('interval_ms', '')} ms")
            detail.append(f"{int(snapshot.get('samples', 0)):,} 个采样")
            if snapshot.get("missed"):
                detail.append(f"跳过 {int(snapshot['missed']):,}")
            if snapshot.get("state") == "waiting" and snapshot.get("error"):
                detail.append(snapshot["error"])
            if self.dirty():
                detail.append("观察项有变化，重新开始后生效")
        elif not self._supported:
            detail.append("当前后端不支持变量采样")
        self.state_detail.setText(" · ".join(str(part) for part in detail))

    def _state_message(self, level: str, title: str, body: str, action=None) -> None:
        self.show_banner(level, title, body, action)
        self._state_banner = True

    def show_banner(self, level: str, title: str, body: str = "", action=None) -> None:
        self._state_banner = False
        super().show_banner(level, title, body, action)

    def clear_banner(self) -> None:
        self._state_banner = False
        super().clear_banner()

    # --- after flashing --------------------------------------------------------------------------

    def _target_written(self) -> None:
        """The firmware or data changed under the watch: continue as is, or with a rebuilt ELF."""
        self._fresh = None
        path = self.elf_path()
        needs_elf = any(row.item is not None and "address" not in row.spec for row in self.model.rows)
        if self.elf is None or not path or not needs_elf:
            self._state_message(
                "warning",
                "固件已写入，采样已暂停",
                "按地址添加的观察项不随固件变化，可以直接继续。",
                ("继续采样", self.resume_requested.emit),
            )
            return
        self._state_message("warning", "固件已写入，采样已暂停", "正在检查 ELF 是否有变化…")
        token = self._elf_token
        self.loader.run(
            load_elf,
            path,
            done=lambda elf: self._checked_after_write(token, elf),
            failed=lambda message, _code: self._checked_after_write(token, None, message),
        )

    def _checked_after_write(self, token: int, elf, problem: str = "") -> None:
        if token != self._elf_token or self.snapshot.get("reason") != "target_written":
            return
        if elf is None:
            self._state_message(
                "warning",
                "固件已写入，采样已暂停",
                f"无法读取 ELF（{problem}）。地址没有变化时可以直接继续。",
                ("继续采样", self.resume_requested.emit),
            )
        elif elf.sha256 == self.elf.sha256:
            self._state_message(
                "warning",
                "固件已写入，采样已暂停",
                f"{elf.name} 没有变化，变量地址不变，可以直接继续。",
                ("继续采样", self.resume_requested.emit),
            )
        else:
            self._fresh = elf
            self._state_message(
                "warning",
                "固件已写入，采样已暂停",
                f"{elf.name} 已重新编译：按新的 ELF 重新解析观察项，再重新开始采样（曲线从头开始）。",
                ("重新解析并开始", self.reload_and_restart),
            )

    def reload_and_restart(self) -> None:
        """Adopt the rebuilt ELF, resolve every row again and start a new watch with what resolves."""
        elf, self._fresh = self._fresh, None
        if elf is None:
            return
        self._elf_token += 1
        token = self._elf_token
        self._state_message("info", "正在重新解析观察项…", f"{elf.name}：扫描调试信息。")
        self.loader.run(
            elf.scan_full,
            done=lambda scanned: self._restart_with(token, scanned),
            failed=lambda message, _code: self._restart_with(token, elf, message),
        )

    def _restart_with(self, token: int, elf, problem: str = "") -> None:
        if token != self._elf_token:
            return
        self.elf = elf
        self.model.symbolize = elf.symbolize
        self._elf_note = ""
        self._resolve_rows(final=True)
        self._show_elf()
        failed = self.failed_rows()
        if not any(row.item is not None for row in self.model.rows):
            self._state_message(
                "error", "没有可以采样的观察项", "所有观察项在新的 ELF 中都解析失败，见标红的行。"
            )
            return
        self.clear_banner()
        if failed:
            names = "、".join(row.name for row in failed[:4]) + (" 等" if len(failed) > 4 else "")
            self._note(f"{len(failed)} 项在新的 ELF 中解析失败（{names}），已跳过；见标红的行。", "error")
        if problem:
            self._note(f"扫描函数内的静态变量失败：{problem}", "error")
        self.start_requested.emit()

    # --- records ---------------------------------------------------------------------------------

    def _record_toggled(self, on: bool) -> None:
        if on:
            if self.active and self._record is None:
                self._start_record()
        else:
            self._stop_record("user")
        self._show_record()

    def _elf_meta(self, items: list[dict]) -> dict | None:
        shas = {item["source"].get("elf_sha256") for item in items if item["source"].get("elf_sha256")}
        if self.elf is not None and self.elf.sha256 in shas:
            return {"name": self.elf.name, "sha256": self.elf.sha256}
        return None

    def _start_record(self) -> None:
        stream = self.stream
        if stream is None or stream.ended:
            return
        items = [item for _, item in stream.items]
        device = self._device
        options = {
            "started": stream.started,
            "interval_ms": stream.interval_ms,
            "elf": self._elf_meta(items),
            "target": device.get("target", ""),
            "probe": {key: device[key] for key in ("backend", "probe_type", "probe_id") if device.get(key)},
        }
        holder = {
            "record": None,
            "failed": False,
            "closed": False,
            "stream": stream.id,
            "rows": 0,
            "missed": int(self.snapshot.get("missed", 0)),
            "summary": None,
        }
        self._record = holder
        stream.recorded = True
        self.writer.run(
            _open_record,
            holder,
            self._record_dir,
            items,
            options,
            done=lambda summary: self._record_opened(holder, summary),
            failed=lambda message, _code: self._record_failed(holder, message),
        )
        self._show_record()

    def _record_opened(self, holder: dict, summary: dict) -> None:
        holder["summary"] = summary
        self._show_record()

    def _record_wrote(self, holder: dict, rows) -> None:
        if rows is not None:
            holder["rows"] = rows
            self._show_record()  # Also after the last batch, when no refresh follows (paused, stopped).

    def _stop_record(self, reason: str) -> None:
        holder, self._record = self._record, None
        if holder is None:
            return
        missed = max(0, int(self.snapshot.get("missed", 0)) - holder["missed"])
        self._last_record = holder
        self.writer.run(
            _close_record,
            holder,
            reason,
            missed,
            done=lambda summary: self._record_closed(holder, summary),
            failed=lambda message, _code: self._record_failed(holder, message, closing=True),
        )
        self._show_record()

    def _record_closed(self, holder: dict, summary) -> None:
        if summary:
            holder["summary"] = summary
            holder["rows"] = summary.get("rows", holder["rows"])
        holder["saved"] = True  # Every sample queued before the stop is in the file now.
        self._show_record()

    def _record_failed(self, holder: dict, message: str, closing: bool = False) -> None:
        if holder.get("reported"):
            return
        holder["reported"] = True
        holder["error"] = message
        if holder is self._record:
            self._record = None
            self._last_record = holder
            self.writer.run(_close_record, holder, "write_failed", 0)  # Let go of the file.
            self.record_button.blockSignals(True)
            self.record_button.setChecked(False)
            self.record_button.blockSignals(False)
        title = "记录文件没有正常关闭" if closing else "记录已停止"
        self.show_banner("error", title, f"{message}。采样继续进行，界面中的数值和曲线不受影响。")
        self._show_record()

    def _show_record(self) -> None:
        holder = self._record or self._last_record
        live = self._record is not None
        summary = (holder or {}).get("summary") or {}
        path = summary.get("csv", "")
        name = Path(path).name if path else ""
        if live:
            text = f"正在记录 {name} · {holder['rows']:,} 行" if name else "正在创建记录文件…"
        elif holder is not None and holder.get("error"):
            text = f"记录出错：{holder['error']}"
        elif holder is not None and name and not holder.get("saved"):
            text = f"正在保存 {name}…"
        elif holder is not None and name:
            text = f"已保存 {name} · {holder['rows']:,} 行"
        elif self.record_button.isChecked():
            text = "开始采样后记录到文件。"
        else:
            text = "不记录。点上方的“记录”，把每个采样写入 CSV（UTF-8，Excel 可直接打开）和描述文件。"
        self.record_status.setText(text)
        self.record_status.setToolTip(path)
        self.record_button.setText("记录中" if live else "记录")

    def record_path(self) -> str:
        holder = self._record or self._last_record
        return ((holder or {}).get("summary") or {}).get("csv", "")

    def _choose_record_dir(self) -> None:
        path = QFileDialog.getExistingDirectory(self, "选择变量记录的目录", self._record_dir)
        if path:
            self.set_record_dir(path)

    def set_record_dir(self, path: str) -> None:
        self._record_dir = native_path(path) or record_default()
        self.record_dir_label.setText(self._record_dir)

    def _open_record_dir(self) -> None:
        folder = Path(self._record_dir)
        folder.mkdir(parents=True, exist_ok=True)
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(folder)))

    # --- history ---------------------------------------------------------------------------------

    def _history_edited(self) -> None:
        text = self.history_combo.currentText().replace(",", "").replace("，", "").strip()
        try:
            value = number(text, "显示历史")
            if not MIN_HISTORY <= value <= MAX_HISTORY:
                raise ToolError(f"显示历史须在 {MIN_HISTORY:,}–{MAX_HISTORY:,} 个采样之间")
        except ToolError as exc:
            set_prop(self.history_combo, "invalid", True)
            self.history_combo.setToolTip(str(exc))
            return
        set_prop(self.history_combo, "invalid", False)
        self.set_history_size(value)

    def set_history_size(self, value: int) -> None:
        self._history_size = min(max(int(value), MIN_HISTORY), MAX_HISTORY)
        self.history.set_capacity(self._history_size)
        self.history_combo.blockSignals(True)
        index = self.history_combo.findData(self._history_size)
        if index >= 0:
            self.history_combo.setCurrentIndex(index)
        else:
            self.history_combo.setEditText(f"{self._history_size:,}")
        self.history_combo.blockSignals(False)
        self._mark()

    # --- from the window -------------------------------------------------------------------------

    def set_device(self, info: dict) -> None:
        """Target and probe of the connection, for the description of a record."""
        self._device = dict(info or {})

    def refresh_colors(self) -> None:
        self.chart.refresh_colors()
        line_key.cache_clear()
        self.model.changed()
        self._drawn = False
        self._mark()

    def wait(self, msecs: int = 5000) -> None:
        self.loader.wait(msecs)
        self.writer.wait(msecs)

    def shutdown(self) -> None:
        """The window closes: finish the record (its watch stops with the worker)."""
        self._stop_record("shutdown")

    # --- settings --------------------------------------------------------------------------------

    def config_data(self) -> dict:
        """What a project file keeps: the ELF, the rows and the sampling period."""
        items = []
        for row in self.model.rows:
            spec = dict(row.spec)
            if row.plot:
                spec["plot"] = True
            items.append(spec)
        interval = self.interval.text().strip()
        try:
            interval = self.interval_ms()
        except ToolError:
            pass
        return {"elf": self.elf_path(), "interval_ms": interval, "items": items}

    def apply_config(self, data) -> None:
        if not isinstance(data, dict):
            return
        interval = data.get("interval_ms", DEFAULT_INTERVAL)
        if isinstance(interval, bool) or not isinstance(interval, (int, str)):
            interval = DEFAULT_INTERVAL
        self.interval.setText(str(interval))
        rows = []
        specs = data.get("items")
        for spec in (specs if isinstance(specs, list) else [])[: core.MAX_ITEMS]:
            if not isinstance(spec, dict):
                continue
            clean = {
                key: spec[key] for key in ("expression", "address", "kind", "count", "endian") if key in spec
            }
            if not isinstance(clean.get("expression", ""), str) or not (
                "expression" in clean or "address" in clean
            ):
                continue
            row = self._new_row(clean, pending="address" not in clean)
            row.plot = bool(spec.get("plot"))
            if "address" in clean:
                try:
                    row.item = self._resolve_spec(clean)
                except ToolError as exc:
                    row.error = str(exc)
            rows.append(row)
        slots = iter(range(MAX_SERIES))
        for row in rows:
            row.slot = next(slots, None) if row.plot else None
            row.plot = row.slot is not None
        self.model.reset(rows)
        self._wave_uid = None
        path = data.get("elf")
        path = native_path(path) if isinstance(path, str) else ""
        self.elf_edit.setText(path)
        if self.elf is not None and path == native_path(str(self.elf.path)):
            self._resolve_rows(final=self._elf_note != "scanning")
        else:
            self._load_elf(path)
            if not path:
                self._resolve_rows(final=True)
        self._rows_changed()

    def view_data(self) -> dict:
        return {
            "history": self._history_size,
            "window": float(self.window_combo.currentData() or 0.0),
            "mode": "wave" if self.mode.currentIndex() == 1 else "time",
            "hex": self.hex_button.isChecked(),
            "panel": self._panel_wanted,
            "record": self.record_button.isChecked(),
            # "" for the default folder, relative inside the tool folder: it follows when the tool moves.
            "record_dir": saved_dir(self._record_dir, default_watch_dir()),
            "split": self.split.sizes(),
        }

    def apply_view(self, data) -> None:
        if not isinstance(data, dict):
            return
        history = data.get("history")
        if isinstance(history, int) and not isinstance(history, bool):
            self.set_history_size(history)
        window = data.get("window")
        if isinstance(window, (int, float)) and not isinstance(window, bool):
            index = self.window_combo.findData(float(window))
            if index >= 0:
                self.window_combo.setCurrentIndex(index)
        if data.get("mode") in ("time", "wave"):
            self.mode.setCurrentIndex(1 if data["mode"] == "wave" else 0)
        for key, widget in (("hex", self.hex_button), ("record", self.record_button)):
            if isinstance(data.get(key), bool):
                widget.setChecked(data[key])
        if isinstance(data.get("panel"), bool):
            self._panel_wanted = data["panel"]
            self._show_panel(self._panel_wanted and not self._narrow)
        folder = data.get("record_dir")
        if isinstance(folder, str):
            self.set_record_dir(folder_from(folder, default_watch_dir()))
        sizes = data.get("split")
        if isinstance(sizes, list) and len(sizes) == 2 and all(isinstance(s, int) and s > 0 for s in sizes):
            self.split.setSizes(sizes)
