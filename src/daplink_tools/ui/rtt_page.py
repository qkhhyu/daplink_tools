"""RTT terminal page: capture session, terminal view, sending and capture settings.

Like the other pages it never talks to the worker. MainWindow runs the commands (connecting first
when needed), passes the worker's ``rtt_*`` events here and owns the queue of bytes to send.
Pausing the *display* only freezes this view; capture and the log files go on underneath.

The worker writes each capture's log files from the first byte. "保存日志" in the header row says
whether they are kept, and can change while capturing and after stopping, until the next start.
"""

from __future__ import annotations

import base64
import binascii
import codecs
import re
import threading
from datetime import datetime
from pathlib import Path

from PySide6.QtCore import QEvent, QObject, QStandardPaths, Qt, QTimer, QUrl, Signal
from PySide6.QtGui import (
    QColor,
    QDesktopServices,
    QFont,
    QIcon,
    QKeySequence,
    QPalette,
    QShortcut,
    QTextCharFormat,
    QTextCursor,
)
from PySide6.QtWidgets import (
    QApplication,
    QButtonGroup,
    QCheckBox,
    QComboBox,
    QFileDialog,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMenu,
    QPlainTextEdit,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from daplink_tools.core.models import ToolError, number
from daplink_tools.paths import default_record_dir as tool_record_dir
from daplink_tools.paths import folder_from, saved_dir

from . import icons, theme
from .pages import Page
from .rtt_export import Exported, export_name, write_full_log
from .rtt_transcript import HEX_WIDTH, MAX_LINES, Entry, Packet, Transcript, hex_rows, prefix
from .widgets import (
    AutoStack,
    Dot,
    ElidedLabel,
    FileDropEdit,
    Segmented,
    button,
    combo,
    divider,
    hex_address,
    human_size,
    label,
    line_edit,
    mono_font,
    native_path,
    range_text,
    set_prop,
    vline,
)

STATES = {
    "stopped": ("未启动", "neutral"),
    "searching": ("正在查找控制块", "accent"),
    "running": ("接收中", "success"),
    "paused": ("采集已暂停", "warning"),
    "disconnected": ("连接中断", "warning"),
    "error": ("采集出错", "danger"),
}
SEARCH_NOTES = {
    "user": ("恢复采集，重新查找控制块…", "info"),
    "control_block_changed": ("控制块已变化（目标可能已复位），重新查找…", "warning"),
    "reconnected": ("已重新连接同一探针，重新查找控制块…", "info"),
}
STOP_NOTES = {
    "user": "采集已停止",
    "connect": "重新连接目标，采集已停止",
    "disconnect": "目标已断开，采集已停止",
    "shutdown": "后端退出，采集已停止",
    "worker_exit": "后端已停止，采集已结束",
    "flow": "自动验证结束，采集已停止",
}
LINE_ENDINGS = (("LF", "\n"), ("CR LF", "\r\n"), ("CR", "\r"), ("无换行", ""))
PAUSE_TIPS = {  # The pause button's tooltip, by whether it resumes; it names the action for the icon-only header.
    False: "暂停采集：停止读取目标缓冲区，CPU 继续运行；缓冲区写满后固件的输出可能丢失",
    True: "恢复采集：重新查找控制块并继续接收；不会让目标 CPU 运行",
}
ENCODINGS = ("utf-8", "gb18030", "latin-1", "ascii")
ELF_SUFFIXES = (".elf", ".axf", ".out")
LOCATE_MODES = ("scan", "address", "elf")
MAX_SEND = 65536  # One rtt_send; the worker rejects larger payloads.
MAX_PENDING = 1 << 20  # Accepted for sending but not yet read by the target.
MAX_RECALL = 30
HEX_SPLIT = HEX_WIDTH * 3 - 1  # Hex digits, then the ASCII column.
# Below this page width the settings panel would squeeze the terminal, so it folds away.
NARROW_WIDTH = 1060
# The settings panel at its narrowest. A font with wider glyphs widens it, see RttPage._fit_settings.
SETTINGS_WIDTH = 316
HEADER_LEVELS = 4  # How far the header row gives way when it does not fit, see _set_header_level.
FONT_MIN, FONT_DEFAULT, FONT_MAX = 9, 13, 24  # Terminal text size in px.
DETACHED_MARGINS = (16, 12, 16, 14)  # In its own window the page needs less air around it.
MIB = 1024 * 1024
MAX_FREE_MB = 1 << 20  # 1 TiB. The worker takes any byte count; the field stays sensible.
KEEP_TIPS = {
    # (the capture in view has log files, they are kept)
    (True, True): "本次日志会保存。关闭后改为临时文件，下次开始采集或退出程序时删除",
    (True, False): "本次日志未保存，下次开始采集或退出程序时删除。打开即保存从采集开始的全部内容",
    (False, True): "开始采集后，从第一个字节起写日志文件并保存",
    (False, False): "开始采集后只写临时日志文件，下次开始采集或退出程序时删除；采集中或停止后仍可改为保存",
}
FILTER_TIPS = {
    False: "只显示包含这段文字的行，不区分大小写；不影响接收和记录",
    True: "HEX 视图按收到的数据包逐字节显示，不按文字过滤；切回文本视图后过滤恢复",
}


# --- helpers ----------------------------------------------------------------------------------


def received_time(value) -> datetime:
    """The event's host receive time (UTC), shown in local time."""
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00")).astimezone()
    except ValueError:
        return datetime.now().astimezone()


def local_now() -> datetime:
    return datetime.now().astimezone()


def default_record_dir() -> str:
    return native_path(str(tool_record_dir()))


def _legacy_record_dir() -> Path:
    documents = QStandardPaths.writableLocation(QStandardPaths.StandardLocation.DocumentsLocation)
    return Path(documents or Path.home()) / "DAPLinkTools" / "rtt"


def locate_text(config: dict | None) -> str:
    config = config or {}
    if config.get("address") is not None:
        return f"控制块地址 {hex_address(config['address'])}"
    if config.get("elf"):
        return f"ELF 符号 _SEGGER_RTT（{Path(config['elf']).name}）"
    if config.get("scan_start") is not None:
        return f"扫描 {range_text(config['scan_start'], config['scan_size'])}"
    return "自动扫描 RAM"


def channel_label(channel: dict) -> str:
    name = str(channel.get("name") or "")
    return f"{channel['index']} · {name[:14]}" if name else f"通道 {channel['index']}"


def channel_names(channels: list[dict]) -> str:
    return "、".join(f"{c['index']} {c.get('name') or ''}".strip() for c in channels) or "无"


def parse_hex(text: str) -> bytes:
    """Bytes typed as ``01 02 A0 FF``, ``0102A0FF`` or ``0x01, 0x02``."""
    cleaned = re.sub(r"0[xX]|[\s,，;:\-]", "", text)
    if not cleaned:
        raise ToolError("请输入要发送的十六进制字节")
    if len(cleaned) % 2 or re.search(r"[^0-9a-fA-F]", cleaned):
        raise ToolError("请输入成对的十六进制字节，例如 01 02 A0 FF")
    return bytes.fromhex(cleaned)


def bounded_text(text: str, name: str, low: int, high: int) -> int:
    try:
        value = int(text.strip())
    except ValueError as exc:
        raise ToolError(f"{name}请填写 {low} 到 {high} 之间的整数") from exc
    if not low <= value <= high:
        raise ToolError(f"{name}请填写 {low} 到 {high} 之间的整数")
    return value


def _mark(edit: QLineEdit, problem: str) -> None:
    set_prop(edit, "invalid", bool(problem))
    edit.setToolTip(problem)


def watch_optional(edit: QLineEdit, name: str) -> None:
    """Outline a number field in red while it holds an invalid number; empty is allowed."""

    def check(text: str) -> None:
        problem = ""
        if text.strip():
            try:
                number(text, name)
            except ToolError as exc:
                problem = str(exc)
        _mark(edit, problem)

    edit.textChanged.connect(check)


def watch_bounded(edit: QLineEdit, name: str, low: int, high: int) -> None:
    def check(text: str) -> None:
        try:
            bounded_text(text, name, low, high)
        except ToolError as exc:
            _mark(edit, str(exc))
        else:
            _mark(edit, "")

    edit.textChanged.connect(check)


# --- small widgets ----------------------------------------------------------------------------


class HistoryEdit(QLineEdit):
    """Up and Down recall earlier input, as in a shell."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.history: list[str] = []
        self._index = 0
        self._draft = ""

    def remember(self, text: str) -> None:
        if text and (not self.history or self.history[-1] != text):
            self.history.append(text)
            del self.history[:-MAX_RECALL]
        self._index = len(self.history)

    def keyPressEvent(self, event) -> None:  # noqa: N802
        key = event.key()
        if key in (Qt.Key.Key_Up, Qt.Key.Key_Down) and self.history:
            if self._index >= len(self.history):
                self._draft = self.text()
            step = -1 if key == Qt.Key.Key_Up else 1
            self._index = max(0, min(len(self.history), self._index + step))
            self.setText(self.history[self._index] if self._index < len(self.history) else self._draft)
            return
        super().keyPressEvent(event)


class ChannelTabs(QFrame):
    """All channels, or one up channel; rebuilt when the firmware's channel list changes."""

    changed = Signal(object)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("segmented")
        self.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        self._layout = QHBoxLayout(self)
        self._layout.setContentsMargins(3, 3, 3, 3)
        self._layout.setSpacing(2)
        self.group = QButtonGroup(self)
        self.group.setExclusive(True)
        self.group.idClicked.connect(lambda index: self.changed.emit(self._values[index]))
        self._values: list[int | None] = []
        self._key = None
        self.set_channels([])

    def current(self) -> int | None:
        index = self.group.checkedId()
        return self._values[index] if 0 <= index < len(self._values) else None

    def values(self) -> list[int]:
        return [value for value in self._values if value is not None]

    def labels(self) -> list[str]:
        return [self.group.button(index).text() for index in range(len(self._values))]

    def set_channels(self, channels: list[dict], captured: set[int] | None = None) -> None:
        key = (
            tuple((c["index"], str(c.get("name") or ""), bool(c.get("active"))) for c in channels),
            tuple(sorted(captured)) if captured is not None else None,
        )
        if key == self._key:
            return
        self._key = key
        current = self.current()
        for item in self.group.buttons():
            self.group.removeButton(item)
            self._layout.removeWidget(item)
            item.deleteLater()
        self._values = [None, *[channel["index"] for channel in channels]]
        compact = len(channels) > 3  # Many channels: numbers only, names in the tooltips.
        usable: set = {None}
        for position, value in enumerate(self._values):
            item = QPushButton()
            item.setObjectName("segment")
            item.setCheckable(True)
            item.setCursor(Qt.CursorShape.PointingHandCursor)
            if value is None:
                item.setText("全部")
                item.setToolTip("全部上行通道，以及发送记录和提示")
            else:
                channel = channels[position - 1]
                item.setText(str(value) if compact else channel_label(channel))
                tip = f"上行通道 {value}"
                if channel.get("name"):
                    tip += f" · {channel['name']}"
                tip += f"\n缓冲区 {human_size(int(channel.get('size') or 0))}"
                if not channel.get("active"):
                    tip += "\n固件未启用此通道"
                    item.setEnabled(False)
                elif captured is not None and value not in captured:
                    tip += "\n不在本次接收的通道中"
                    item.setEnabled(False)
                else:
                    usable.add(value)
                item.setToolTip(tip)
            self.group.addButton(item, position)
            self._layout.addWidget(item)
        index = self._values.index(current) if current in usable else 0
        self.group.button(index).setChecked(True)
        if self._values[index] != current:
            self.changed.emit(self._values[index])

    def select(self, value: int | None) -> None:
        if value in self._values and self.group.button(self._values.index(value)).isEnabled():
            self.group.button(self._values.index(value)).setChecked(True)
            self.changed.emit(value)


# --- terminal ---------------------------------------------------------------------------------


class RttTerminal(QPlainTextEdit):
    """Renders transcript changes in batches, and follows new output until the user scrolls up."""

    follow_changed = Signal(bool)
    hold_clicked = Signal()
    zoom_requested = Signal(int)  # Steps: positive for larger text.

    def __init__(self, transcript: Transcript, parent=None):
        super().__init__(parent)
        self.transcript = transcript
        self.setObjectName("rttTerminal")
        self.setReadOnly(True)
        self.setUndoRedoEnabled(False)
        self.setMaximumBlockCount(MAX_LINES)
        self.font_size = FONT_DEFAULT
        self._wheel = 0  # Ctrl+wheel angle not yet turned into a zoom step (touchpads send small ones).
        self.setFont(mono_font(FONT_DEFAULT))  # The stylesheet sets the same font; it wins once polished.
        self.setLineWrapMode(QPlainTextEdit.LineWrapMode.WidgetWidth)
        self.setTextInteractionFlags(
            Qt.TextInteractionFlag.TextSelectableByMouse | Qt.TextInteractionFlag.TextSelectableByKeyboard
        )
        self.setMinimumHeight(180)
        self.setPlaceholderText("还没有输出。点击「开始采集」后，固件经 RTT 输出的内容显示在这里。")
        palette = self.palette()
        palette.setColor(QPalette.ColorRole.PlaceholderText, QColor(theme.TERMINAL["muted"]))
        self.setPalette(palette)
        self._tab_stops()
        self.channel: int | None = None
        self.needle = ""
        self.timestamps = True
        self.hex = False
        self.follow = True
        self._last = 0  # Id of the item on the last line.
        self._content = False
        self._formats: dict = {}
        self._needle: re.Pattern | None = None
        bar = self.verticalScrollBar()
        bar.rangeChanged.connect(lambda *_: self._stick())
        bar.actionTriggered.connect(lambda _: QTimer.singleShot(0, self._user_moved))
        self.jump = self._overlay("跳到最新", "follow")
        self.jump.clicked.connect(lambda: self.set_follow(True))
        self.hold = self._overlay("", "eye_off")
        self.hold.clicked.connect(self.hold_clicked.emit)

    def _tab_stops(self) -> None:
        self.setTabStopDistance(self.fontMetrics().horizontalAdvance(" ") * 4)

    def set_font_size(self, size: int) -> None:
        """Text size in px. The application stylesheet fixes 13 px; a rule on the widget itself wins."""
        self.font_size = size
        self.setStyleSheet(f"QPlainTextEdit#rttTerminal {{ font-size: {size}px; }}")

    def changeEvent(self, event) -> None:  # noqa: N802
        super().changeEvent(event)
        if event.type() == QEvent.Type.FontChange:
            self._tab_stops()

    def _overlay(self, text: str, icon_name: str) -> QPushButton:
        item = QPushButton(text, self)
        item.setObjectName("jumpLatest")
        item.setCursor(Qt.CursorShape.PointingHandCursor)
        icons.bind(item, icon_name, "accent_text")
        item.hide()
        return item

    # formats

    def _format(self, color: str, bold: bool = False, highlight: bool = False) -> QTextCharFormat:
        key = (color, bold, highlight)
        result = self._formats.get(key)
        if result is None:
            result = QTextCharFormat()
            result.setForeground(QColor(color))
            if bold:
                result.setFontWeight(QFont.Weight.Bold)
            if highlight:
                result.setBackground(QColor(theme.TERMINAL["highlight"]))
            self._formats[key] = result
        return result

    def _style(self, style: str) -> QTextCharFormat:
        palette = theme.TERMINAL
        if style.startswith("channel"):
            colors = palette["channels"]
            return self._format(colors[int(style[7:]) % len(colors)], True)
        return self._format(palette[style])

    def _insert(self, cursor: QTextCursor, text: str, color: str, bold: bool = False) -> None:
        position = 0
        if self._needle is not None:
            for match in self._needle.finditer(text):
                if match.start() > position:
                    cursor.insertText(text[position : match.start()], self._format(color, bold))
                cursor.insertText(match.group(0), self._format(color, bold, True))
                position = match.end()
        if position < len(text):
            cursor.insertText(text[position:], self._format(color, bold))

    def _write(self, cursor: QTextCursor, entry: Entry) -> None:
        palette = theme.TERMINAL
        for text, style in prefix(entry, self.timestamps, self.channel is None):
            cursor.insertText(text, self._style(style))
        if entry.kind == "sys":
            color = palette["muted"] if entry.level in ("", "info") else palette[entry.level]
            self._insert(cursor, entry.text, color)
        elif entry.kind == "tx":
            self._insert(cursor, entry.text, palette["tx"])
        else:
            base = palette[entry.level] if entry.level in ("error", "warning", "debug") else palette["text"]
            for text, color, bold in entry.spans:
                self._insert(cursor, text, palette[color] if color else base, bold)

    def _new_block(self, cursor: QTextCursor) -> None:
        cursor.movePosition(QTextCursor.MoveOperation.End)
        if self._content:
            cursor.insertBlock()
        self._content = True

    def _append_entry(self, cursor: QTextCursor, entry: Entry) -> None:
        self._new_block(cursor)
        self._write(cursor, entry)
        self._last = entry.id

    def _rewrite_last(self, cursor: QTextCursor, entry: Entry) -> None:
        cursor.movePosition(QTextCursor.MoveOperation.End)
        cursor.movePosition(QTextCursor.MoveOperation.StartOfBlock, QTextCursor.MoveMode.KeepAnchor)
        cursor.removeSelectedText()
        self._write(cursor, entry)

    def _append_packet(self, cursor: QTextCursor, packet: Packet) -> None:
        palette = theme.TERMINAL
        parts = prefix(packet, self.timestamps, self.channel is None)
        width = sum(len(text) for text, _ in parts)
        digits = self._format(palette["tx"] if packet.kind == "tx" else palette["text"])
        dim = self._format(palette["muted"])
        for index, row in enumerate(hex_rows(packet.data)):
            self._new_block(cursor)
            if index == 0:
                for text, style in parts:
                    cursor.insertText(text, self._style(style))
            elif width:
                cursor.insertText(" " * width, dim)
            cursor.insertText(row[:HEX_SPLIT], digits)
            cursor.insertText(row[HEX_SPLIT:], dim)
        self._last = packet.id

    # updates

    def visible(self, item: Entry | Packet) -> bool:
        return Transcript.visible(item, self.channel, "" if self.hex else self.needle)

    def apply(self, changes: list) -> None:
        """Render one batch of transcript changes."""
        done: set[int] = set()
        cursor = QTextCursor(self.document())
        cursor.beginEditBlock()
        for operation, item in changes:
            if self.hex:
                if operation == "packet" and self.visible(item):
                    self._append_packet(cursor, item)
            elif operation == "append":
                done.add(item.id)  # Rendered with its final text; later updates in the batch are moot.
                if self.visible(item):
                    self._append_entry(cursor, item)
            elif operation == "update" and item.id not in done:
                done.add(item.id)
                if item.id == self._last:
                    self._rewrite_last(cursor, item)
                elif item.id > self._last and self.visible(item):  # A filter matches it now.
                    self._append_entry(cursor, item)
        cursor.endEditBlock()
        self._stick()

    def rebuild(self) -> None:
        self.clear()
        self._content = False
        self._last = 0
        self._needle = (
            re.compile(re.escape(self.needle), re.IGNORECASE) if self.needle and not self.hex else None
        )
        cursor = QTextCursor(self.document())
        cursor.beginEditBlock()
        if self.hex:
            packets = [packet for packet in self.transcript.packets if self.visible(packet)]
            rows, start = 0, len(packets)
            while start and rows + -(-len(packets[start - 1].data) // HEX_WIDTH) <= MAX_LINES:
                start -= 1
                rows += -(-len(packets[start].data) // HEX_WIDTH)
            for packet in packets[start:]:
                self._append_packet(cursor, packet)
        else:
            for entry in self.transcript.entries:
                if self.visible(entry):
                    self._append_entry(cursor, entry)
        cursor.endEditBlock()
        self._stick()

    def line_count(self) -> int:
        return self.document().blockCount() if self._content else 0

    def set_hold(self, text: str) -> None:
        self.hold.setText(text)
        self.hold.setVisible(bool(text))
        self._place_overlays()

    # following new output

    def _stick(self) -> None:
        if self.follow:
            bar = self.verticalScrollBar()
            bar.setValue(bar.maximum())

    def _user_moved(self) -> None:
        bar = self.verticalScrollBar()
        at_end = bar.value() >= bar.maximum()
        if at_end != self.follow:
            self.set_follow(at_end)

    def set_follow(self, follow: bool) -> None:
        changed = follow != self.follow
        self.follow = follow
        self.jump.setVisible(not follow)
        self._place_overlays()
        self._stick()
        if changed:
            self.follow_changed.emit(follow)

    def wheelEvent(self, event) -> None:  # noqa: N802
        if event.modifiers() & Qt.KeyboardModifier.ControlModifier:  # Zoom, as in editors and browsers.
            self._wheel += event.angleDelta().y()
            steps = int(self._wheel / 120)
            if steps:
                self._wheel -= steps * 120
                self.zoom_requested.emit(steps)
            event.accept()
            return
        super().wheelEvent(event)
        self._user_moved()

    def keyPressEvent(self, event) -> None:  # noqa: N802
        super().keyPressEvent(event)
        if event.key() in (
            Qt.Key.Key_PageUp,
            Qt.Key.Key_PageDown,
            Qt.Key.Key_Up,
            Qt.Key.Key_Down,
            Qt.Key.Key_Home,
            Qt.Key.Key_End,
        ):
            self._user_moved()

    def resizeEvent(self, event) -> None:  # noqa: N802
        super().resizeEvent(event)
        self._place_overlays()

    def _place_overlays(self) -> None:
        area = self.viewport().geometry()
        for item in (self.jump, self.hold):
            item.adjustSize()
            item.raise_()
        self.jump.move(area.right() - self.jump.width() - 16, area.bottom() - self.jump.height() - 12)
        self.hold.move(area.center().x() - self.hold.width() // 2, area.top() + 10)


class ExportJob(QObject):
    """Writes the complete log on a thread of its own, so a long capture does not freeze the view."""

    done = Signal(object)  # Exported, or the exception that stopped it; arrives on the GUI thread.

    def start(self, files: list[str], target: str, live: bool) -> None:
        threading.Thread(target=self._run, args=(files, target, live), name="rtt-export", daemon=True).start()

    def _run(self, files: list[str], target: str, live: bool) -> None:
        try:
            result = write_full_log(files, target, live=live)
        except Exception as exc:  # noqa: BLE001 - whatever stops it is reported, not lost on the thread.
            result = exc
        try:
            self.done.emit(result)
        except RuntimeError:  # The page is gone.
            pass


# --- page -------------------------------------------------------------------------------------


class RttPage(Page):
    """The RTT terminal. The serial terminal (serial_page.py) is built on it: the class attributes and the
    ``_build_*`` methods are where the two differ."""

    TITLE = "RTT 终端"
    SUBTITLE = "查看固件经 RTT 输出的日志并发送命令。采集在后台进行，切换页面、烧录或读写内存之后自动继续。"
    SETTINGS_TEXT = "采集设置"
    MODE = "rtt"  # Its place in the terminal entry's "RTT / 串口" switch.
    accepts_elf = True  # An ELF dropped on its window gives the control block symbol.

    start_requested = Signal()
    stop_requested = Signal()
    pause_requested = Signal()
    resume_requested = Signal()
    send_requested = Signal(int, object)  # Down channel, bytes.
    cancel_send_requested = Signal()
    resume_target_requested = Signal()
    detach_requested = Signal(bool)  # True: show the page in its own window; False: back in the main one.
    keep_requested = Signal(bool)  # Keep (True) or drop the log files of the capture in view.
    mode_requested = Signal(str)  # "rtt" or "serial": the terminal entry shows that page.

    def __init__(self, parent=None):
        super().__init__(self.TITLE, self.SUBTITLE, parent, max_width=1680)
        self.transcript = Transcript()
        self.snapshot: dict = {"state": "stopped", "enabled": False}
        self.rx_bytes = 0
        self.tx_bytes = 0
        self._announced: tuple = ("", "stopped", "", 0)
        self._binding: tuple = ()
        self._operation = False  # Paused for a foreground operation that has not finished.
        self._state_banner = False
        self._queue: list[tuple] = []
        self._held = 0
        self._pending = 0
        self._program_file = ""
        self._halted = False
        self._down_key: tuple = ()
        self._down_choice = None
        self._settings_wanted = True  # The operator's choice; a narrow window hides the panel anyway.
        self._narrow = False
        self.detached = False  # Shown in its own window rather than in the main window.
        # "保存日志": the choice for the next capture; while the capture in view has log files, theirs.
        self._keep_wanted = True
        self._keep_pending = False  # A keep request is with the worker.
        self._keep_allowed = False  # The window can send one now (no other command is running).
        self._record_label = ("", "")  # Header text of the log indicator: full, short.
        self._header_key: tuple = ()  # What the header row was last fitted for.
        self.header_level = 0
        self._exporting = False
        self._export_target = ("", False)  # Path, and whether capture was still writing.
        self._export_job = ExportJob(self)
        self._export_job.done.connect(self._export_finished)
        margins = self.scroll.widget().layout().contentsMargins()
        self._margins = (margins.left(), margins.top(), margins.right(), margins.bottom())
        self._flush_timer = self._timer(50, self._flush)  # Batches output: no relayout per byte or line.
        self._filter_timer = self._timer(200, self._apply_filter)
        self._pending_timer = self._timer(300, self._show_pending)
        self._fit_timer = self._timer(0, self._fit_settings)

        self._build_header()
        row = QHBoxLayout()
        row.setSpacing(16)
        row.addWidget(self._build_terminal(), 1)
        self.settings_panel = self._build_settings()
        row.addWidget(self.settings_panel)
        self.body.addLayout(row, 1)
        self.settings_button.toggled.connect(self._settings_toggled)
        for keys, callback in (
            (QKeySequence.StandardKey.Find, self._focus_filter),
            ("Ctrl+=", lambda: self.zoom(1)),
            ("Ctrl++", lambda: self.zoom(1)),
            ("Ctrl+-", lambda: self.zoom(-1)),
            ("Ctrl+0", lambda: self.set_font_size(FONT_DEFAULT)),
        ):
            shortcut = QShortcut(QKeySequence(keys), self)
            shortcut.setContext(Qt.ShortcutContext.WidgetWithChildrenShortcut)
            shortcut.activated.connect(callback)
        self.set_font_size(FONT_DEFAULT)  # Sets which zoom actions apply.
        self._initial_state()

    def _initial_state(self) -> None:
        self._sync_locate()
        self._sync_channels_input()
        self.set_snapshot(self.snapshot)
        self.set_actions(start=False, stop=False, pause=False, resume=False)
        self.set_pending(0)

    def _timer(self, msecs: int, callback) -> QTimer:
        timer = QTimer(self)
        timer.setSingleShot(True)
        timer.setInterval(msecs)
        timer.timeout.connect(callback)
        return timer

    def _settings_toggled(self, on: bool) -> None:
        self._settings_wanted = on
        self.settings_panel.setVisible(on)

    def _show_settings(self, on: bool) -> None:
        """Show or hide the panel without changing the operator's choice."""
        self.settings_button.blockSignals(True)
        self.settings_button.setChecked(on)
        self.settings_button.blockSignals(False)
        self.settings_panel.setVisible(on)

    def resizeEvent(self, event) -> None:  # noqa: N802
        super().resizeEvent(event)
        narrow = event.size().width() < NARROW_WIDTH
        if narrow != self._narrow:  # The terminal keeps its room; the button still opens the panel.
            self._narrow = narrow
            self._show_settings(self._settings_wanted and not narrow)
        self._sync_header()

    def showEvent(self, event) -> None:  # noqa: N802
        super().showEvent(event)
        self._fit_settings()

    def changeEvent(self, event) -> None:  # noqa: N802
        super().changeEvent(event)
        timer = getattr(self, "_fit_timer", None)  # Style events also come while the page is built.
        if timer is not None and event.type() in (QEvent.Type.StyleChange, QEvent.Type.FontChange):
            timer.start()  # Once the rows have their new style as well.

    def _fit_settings(self) -> None:
        """Make the settings panel as wide as its widest row beside the vertical scroll bar.

        Its horizontal scroll bar is off, so a row wider than the panel would be cut off on the right.
        How wide the rows are depends on the font: what fits in Microsoft YaHei UI does not fit in a
        fallback font with wider glyphs.
        """
        panel, area = self.settings_panel, self.settings_area
        panel.ensurePolished()
        frame = panel.contentsMargins()
        margins = panel.layout().contentsMargins()
        need = (
            area.widget().minimumSizeHint().width()
            + area.verticalScrollBar().sizeHint().width()
            + 2 * area.frameWidth()
            + frame.left()
            + frame.right()
            + margins.left()
            + margins.right()
        )
        width = max(SETTINGS_WIDTH, need)
        if panel.minimumWidth() != width or panel.maximumWidth() != width:
            panel.setFixedWidth(width)

    # --- building ------------------------------------------------------------------------------

    def _build_mode_switch(self) -> None:
        """ "RTT / 串口" in the title's place: the terminal entry shows one of the two pages."""
        self.mode_switch = Segmented(["RTT", "串口"])
        self.mode_switch.layout().setContentsMargins(2, 2, 2, 2)
        self.mode_switch.setCurrentIndex(0 if self.MODE == "rtt" else 1)
        self.mode_switch.setToolTip(
            f"{self.TITLE}：{self.subtitle.text()}\n切换 RTT 终端与串口终端；两者各自在后台接收，切换不影响接收"
        )
        self.mode_switch.changed.connect(self._mode_clicked)
        self.header.insertWidget(0, self.mode_switch)

    def _mode_clicked(self, index: int) -> None:
        mode = "rtt" if index == 0 else "serial"
        if mode != self.MODE:
            self.mode_switch.blockSignals(True)
            self.mode_switch.setCurrentIndex(0 if self.MODE == "rtt" else 1)  # This page stays what it is.
            self.mode_switch.blockSignals(False)
            self.mode_requested.emit(mode)

    def _build_header(self) -> None:
        """Title, capture state and actions in one row, so the terminal gets the height."""
        self.subtitle.hide()
        self.title.setToolTip(self.subtitle.text())
        self._build_mode_switch()
        self.header.setStretch(1, 0)
        self.title_rule = vline()
        self.header.insertWidget(2, self.title_rule)
        state = QHBoxLayout()
        state.setSpacing(8)
        self.state_dot = Dot()
        self.state_title = QLabel()
        self.state_title.setObjectName("sessionState")
        state.addWidget(self.state_dot)
        state.addWidget(self.state_title)
        self.record_button = button(
            "", self._open_record_dir, variant="ghost", icon_name="record", icon_role="danger"
        )
        set_prop(self.record_button, "iconOnly", False)  # Text comes with the first log files.
        self.target_button = button(
            "目标已暂停 · 继续运行",
            self.resume_target_requested.emit,
            variant="ghost",
            icon_name="play",
            icon_role="warning",
            tooltip="目标 CPU 处于暂停状态，固件不会输出日志。点击让目标继续运行",
        )
        for widget in (self.record_button, self.target_button):
            widget.hide()
            state.addWidget(widget)
        self.state_detail = ElidedLabel("", "muted", Qt.TextElideMode.ElideRight)
        self.state_detail.setMinimumWidth(0)  # Room permitting; the full text is in its tooltip.
        state.addWidget(self.state_detail, 1)
        self.header.insertLayout(3, state, 1)

        actions = self.header_actions
        self.counters = label("", "secondary")
        self.counters.setToolTip(
            "接收：从目标读出的字节，包括界面来不及显示的部分\n发送：已写入目标下行缓冲区的字节"
        )
        actions.addWidget(self.counters)
        actions.addSpacing(4)
        self.keep_button = button("保存日志", variant="toggle")
        self.keep_button.setCheckable(True)
        self.keep_button.setChecked(True)
        self.keep_button.setAccessibleName("保存日志")
        icons.bind(self.keep_button, "save", "text_secondary", checked_role="accent")
        self.keep_button.clicked.connect(self._keep_clicked)  # Clicks only, not setChecked().
        self._pause_label = "暂停采集"  # Or "恢复采集"; the narrowest header shows the icon only.
        self.pause_button = button(self._pause_label, self._pause_or_resume, icon_name="pause")
        self.pause_button.setAccessibleName(self._pause_label)
        self.pause_button.setToolTip(PAUSE_TIPS[False])
        self.stop_button = button(
            "停止", self.stop_requested.emit, icon_name="stop", tooltip="停止采集并关闭日志文件；显示内容保留"
        )
        self.stop_button.setAccessibleName("停止采集")
        self.start_button = button(
            "开始采集",
            self.start_requested.emit,
            variant="primary",
            icon_name="play",
            tooltip="未连接时先以附加方式连接：不复位、不暂停目标",
        )
        self.settings_button = button(
            "采集设置", variant="toggle", tooltip="定位方式、接收通道、日志文件和高级参数"
        )
        self.settings_button.setCheckable(True)
        self.settings_button.setChecked(True)
        icons.bind(self.settings_button, "settings", "text_secondary", checked_role="accent")
        self.window_button = button(
            callback=lambda: self.detach_requested.emit(not self.detached),
            variant="ghost",
            icon_name="popout",
        )
        for widget in (
            self.keep_button,
            self.pause_button,
            self.stop_button,
            self.start_button,
            self.settings_button,
            self.window_button,
        ):
            actions.addWidget(widget)
        self._sync_header()

    def _sync_header(self) -> None:
        """Keep title, state and actions on one row, however wide the page.

        What does not fit gives way in turn: the title (the sidebar names the page), then the
        counters, then the long labels. The state detail shrinks first; its tooltip has it all.
        """
        room = self._header_room()
        key = (
            room,
            self.detached,
            self._record_label,
            self.state_title.text(),
            self.counters.sizeHint().width(),
            tuple(item.text() for item in self._header_items()),
            tuple(item.isHidden() for item in self._header_items()),
        )
        if key != self._header_key:  # Only what changes a width calls for measuring again.
            self._header_key = key
            for level in range(HEADER_LEVELS):
                self._set_header_level(level)
                if level == HEADER_LEVELS - 1 or self._header_width() <= room:
                    break
        if self.detached:
            tip = "放回主窗口（关闭这个窗口也会放回，采集不受影响）"
        else:
            tip = "在独立窗口中打开：可放到另一块屏幕或单独最大化；在其中按 F5 仍可烧录，采集不中断"
        tip = self._say(tip)
        self.window_button.setToolTip(tip)
        self.window_button.setAccessibleName(tip)

    def _say(self, text: str) -> str:
        """Text shared with the serial terminal, in this page's words (see SerialPage.PHRASES)."""
        return text

    def _header_items(self) -> tuple[QWidget, ...]:
        return (
            self.record_button,
            self.target_button,
            self.keep_button,
            self.pause_button,
            self.stop_button,
            self.start_button,
        )

    def _short_labels(self) -> tuple[tuple[QPushButton, str], ...]:
        """Buttons that show their icon only in the narrowest header, with their full labels."""
        return (
            (self.settings_button, self.SETTINGS_TEXT),
            (self.keep_button, "保存日志"),
            (self.pause_button, self._pause_label),
            (self.stop_button, "停止"),
        )

    def _set_header_level(self, level: int) -> None:
        """0: everything; 1: no title; 2: no counters either; 3: short labels and icons too.

        In the main window the "RTT / 串口" switch names the page, so the title stays hidden there;
        a window of its own has the title in its title bar.
        """
        self.header_level = level
        self.title.hide()
        self.title_rule.setVisible(not self.detached)
        self.counters.setVisible(level < 2)
        short = level == HEADER_LEVELS - 1
        for item, text in self._short_labels():
            item.setText("" if short else text)
            set_prop(item, "iconOnly", short)
        self.record_button.setText(self._record_label[1 if short else 0])
        self.target_button.setText("继续运行" if short else "目标已暂停 · 继续运行")

    def _header_room(self) -> int:
        """Width the header row has: the page's, less its margins, within the column's maximum."""
        margins = self.scroll.widget().layout().contentsMargins()
        bar = self.scroll.verticalScrollBar()
        width = self.width() - (bar.width() if bar.isVisible() else 0) - margins.left() - margins.right()
        return min(width, self.header_bar.parentWidget().maximumWidth())

    def _header_width(self) -> int:
        """Narrowest the row can be as it stands; nested layouts would answer from a stale cache."""

        def invalidate(layout) -> None:
            layout.invalidate()
            for index in range(layout.count()):
                child = layout.itemAt(index).layout()
                if child is not None:
                    invalidate(child)

        invalidate(self.header)
        return self.header.minimumSize().width()

    def set_detached(self, detached: bool) -> None:
        """Shown in its own window (True) or in the main window."""
        self.detached = detached
        self.mode_switch.setVisible(not detached)  # A window of its own shows this terminal only.
        self.scroll.widget().layout().setContentsMargins(*(DETACHED_MARGINS if detached else self._margins))
        icons.rebind(self.window_button, "dock" if detached else "popout")
        self._sync_header()

    @staticmethod
    def _toggle(layout: QHBoxLayout, icon_name: str, tooltip: str, checked: bool = False) -> QPushButton:
        item = button(variant="toggle", tooltip=tooltip)
        item.setCheckable(True)
        item.setChecked(checked)
        icons.bind(item, icon_name, "text_secondary", checked_role="accent")
        layout.addWidget(item)
        return item

    def _build_terminal(self) -> QFrame:
        frame = QFrame()
        frame.setProperty("card", True)
        layout = QVBoxLayout(frame)
        layout.setContentsMargins(1, 1, 1, 1)
        layout.setSpacing(0)
        bar = QFrame()
        bar.setObjectName("rttBar")
        tools = QHBoxLayout(bar)
        tools.setContentsMargins(10, 6, 8, 6)
        tools.setSpacing(4)
        self.tabs = ChannelTabs()
        self.tabs.layout().setContentsMargins(2, 2, 2, 2)  # Slimmer than page controls: a terminal toolbar.
        self.tabs.changed.connect(self._channel_changed)
        tools.addWidget(self.tabs)
        tools.addStretch(1)
        self.filter = QLineEdit()
        self.filter.setPlaceholderText("过滤（Ctrl+F）")
        self.filter.setClearButtonEnabled(True)
        self.filter.setMinimumWidth(110)
        self.filter.setMaximumWidth(200)
        self.filter.setToolTip(FILTER_TIPS[False])
        icons.bind(
            self.filter.addAction(QIcon(), QLineEdit.ActionPosition.LeadingPosition), "search", "text_muted"
        )
        self.filter.textChanged.connect(lambda _: self._filter_timer.start())
        tools.addWidget(self.filter)
        tools.addSpacing(6)
        self.time_button = self._toggle(tools, "clock", "显示主机接收时间（不是固件时间戳）", True)
        self.follow_button = self._toggle(tools, "follow", "自动滚动到最新输出；向上滚动时自动停止", True)
        self.freeze_button = self._toggle(tools, "eye_off", "暂停显示：画面停止更新，后台照常接收和记录")
        self.hex_button = self._toggle(tools, "hex", "按十六进制显示原始字节")
        self.time_button.toggled.connect(self._time_toggled)
        self.follow_button.toggled.connect(lambda on: self.terminal.set_follow(on))
        self.freeze_button.toggled.connect(self._freeze_toggled)
        self.hex_button.toggled.connect(self._hex_toggled)
        self.clear_button = button(
            callback=self.clear_view,
            variant="ghost",
            icon_name="trash",
            tooltip="清空显示（不影响接收和记录文件）",
        )
        self.more_button = button(
            variant="ghost", icon_name="more", tooltip="导出完整日志，复制或导出当前视图，调整文字大小"
        )
        menu = QMenu(self.more_button)
        menu.setToolTipsVisible(True)
        self.export_full_action = menu.addAction("导出完整日志…", self.export_full)
        menu.addSeparator()
        view_tip = "只包含当前视图：受通道、过滤和清空影响"
        menu.addAction("复制当前视图", self.copy_view).setToolTip(view_tip)
        menu.addAction("导出当前视图…", self.export_view).setToolTip(view_tip)
        menu.addSeparator()
        # The keys are page shortcuts; "\t" only shows them in the menu, so they are not bound twice.
        self.zoom_in_action = menu.addAction("放大文字\tCtrl+=", lambda: self.zoom(1))
        self.zoom_out_action = menu.addAction("缩小文字\tCtrl+-", lambda: self.zoom(-1))
        self.zoom_reset_action = menu.addAction(
            f"默认大小（{FONT_DEFAULT} px）\tCtrl+0", lambda: self.set_font_size(FONT_DEFAULT)
        )
        self.more_button.setMenu(menu)
        tools.addWidget(self.clear_button)
        tools.addWidget(self.more_button)
        layout.addWidget(bar)
        self.terminal = RttTerminal(self.transcript)
        self.terminal.follow_changed.connect(self._follow_changed)
        self.terminal.hold_clicked.connect(lambda: self.freeze_button.setChecked(False))
        self.terminal.zoom_requested.connect(self.zoom)
        layout.addWidget(self.terminal, 1)
        layout.addWidget(self._build_send())
        return frame

    def _build_send(self) -> QFrame:
        bar = QFrame()
        bar.setObjectName("rttSend")
        layout = QHBoxLayout(bar)
        layout.setContentsMargins(10, 6, 10, 6)
        layout.setSpacing(8)
        self.down = combo()
        self.down.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToContents)
        self.down.setMinimumWidth(124)
        self.down.setPlaceholderText("无下行通道")
        self.down.setToolTip("下行通道：主机 → 目标")
        self.down.activated.connect(self._down_chosen)
        self.send_mode = Segmented(["文本", "HEX"])
        self.send_mode.layout().setContentsMargins(2, 2, 2, 2)
        self.send_mode.changed.connect(self._send_mode_changed)
        self.input = HistoryEdit()
        self.input.setObjectName("rttInput")
        self.input.setMinimumWidth(140)
        self.input.setMaxLength(MAX_SEND + 1)  # Longer pastes are refused by the size check, not cut short.
        self.input.returnPressed.connect(self._send)
        self.input.textChanged.connect(lambda _: self._check_input())
        self.ending = combo()
        self.ending.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToContents)
        for text, value in LINE_ENDINGS:
            self.ending.addItem(text, value)
        self.ending.setToolTip("文本末尾追加的换行符")
        self.pending_label = label("", "hint")
        self.cancel_send = button(
            "取消", self.cancel_send_requested.emit, variant="ghost", tooltip="放弃尚未写入目标的字节"
        )
        self.send_button = button("发送", self._send, variant="primary", icon_name="send")
        layout.addWidget(self.down)
        layout.addWidget(self.send_mode)
        layout.addWidget(self.input, 1)
        for widget in (self.ending, self.pending_label, self.cancel_send, self.send_button):
            layout.addWidget(widget)
        self._send_mode_changed(0)
        return bar

    def _build_settings(self) -> QFrame:
        panel = QFrame()
        panel.setProperty("card", True)
        panel.setFixedWidth(SETTINGS_WIDTH)
        outer = QVBoxLayout(panel)
        outer.setContentsMargins(1, 1, 1, 1)
        area = QScrollArea()
        area.setWidgetResizable(True)
        area.setFrameShape(QFrame.Shape.NoFrame)
        area.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        body = QWidget()
        body.setObjectName("rttSettingsBody")
        layout = QVBoxLayout(body)
        layout.setContentsMargins(18, 16, 16, 16)
        layout.setSpacing(10)

        self.lock_note = label("采集进行中，设置已锁定。停止采集后修改，下次开始时生效。", "hint", wrap=True)
        layout.addWidget(self.lock_note)
        layout.addWidget(label("定位控制块", "section"))
        self.locate = Segmented(["自动扫描", "指定地址", "ELF 符号"])
        self.locate.changed.connect(lambda _: self._sync_locate())
        layout.addWidget(self.locate)
        self.locate_pages = AutoStack()
        scan = QWidget()
        grid = QGridLayout(scan)
        grid.setContentsMargins(0, 2, 0, 0)
        grid.setHorizontalSpacing(8)
        grid.setVerticalSpacing(8)
        self.scan_start = line_edit(mono=True, placeholder="留空扫描全部 RAM")
        watch_optional(self.scan_start, "扫描起始地址")
        self.scan_size = line_edit(mono=True, placeholder="例如 0x40000")
        watch_optional(self.scan_size, "扫描长度")
        grid.addWidget(label("起始地址", "field"), 0, 0)
        grid.addWidget(self.scan_start, 0, 1)
        grid.addWidget(label("长度", "field"), 1, 0)
        grid.addWidget(self.scan_size, 1, 1)
        grid.addWidget(
            label("留空时扫描内存图中全部可读写 RAM，合计不超过 16 MiB。", "muted", wrap=True), 2, 0, 1, 2
        )
        self.locate_pages.addWidget(scan)
        fixed = QWidget()
        fixed_layout = QGridLayout(fixed)
        fixed_layout.setContentsMargins(0, 2, 0, 0)
        fixed_layout.setHorizontalSpacing(8)
        fixed_layout.setVerticalSpacing(8)
        self.address = line_edit(mono=True, placeholder="例如 0x20010000")
        watch_optional(self.address, "控制块地址")
        fixed_layout.addWidget(label("地址", "field"), 0, 0)
        fixed_layout.addWidget(self.address, 0, 1)
        fixed_layout.addWidget(
            label("_SEGGER_RTT 的地址，4 字节对齐，可在 map 文件中查到。", "muted", wrap=True), 1, 0, 1, 2
        )
        self.locate_pages.addWidget(fixed)
        elf = QWidget()
        elf_layout = QVBoxLayout(elf)
        elf_layout.setContentsMargins(0, 2, 0, 0)
        elf_layout.setSpacing(8)
        elf_row = QHBoxLayout()
        elf_row.setSpacing(6)
        self.elf = FileDropEdit(ELF_SUFFIXES)
        self.elf.setPlaceholderText("拖入或选择 ELF / AXF / OUT")
        self.elf_browse = button("选择…", self._choose_elf)
        elf_row.addWidget(self.elf, 1)
        elf_row.addWidget(self.elf_browse)
        elf_layout.addLayout(elf_row)
        self.use_program = button(
            "使用烧录页的固件", self._use_program_file, variant="ghost", icon_name="file"
        )
        elf_layout.addWidget(self.use_program, 0, Qt.AlignmentFlag.AlignLeft)
        elf_layout.addWidget(
            label("只读取 _SEGGER_RTT 符号的地址，不执行文件；没有该符号时改为扫描 RAM。", "muted", wrap=True)
        )
        self.locate_pages.addWidget(elf)
        layout.addWidget(self.locate_pages)
        for edit in (self.scan_start, self.scan_size, self.address, self.elf):
            edit.textChanged.connect(lambda _: self._planned_changed())
        layout.addWidget(divider())

        layout.addWidget(label("接收通道", "section"))
        self.all_channels = QCheckBox("接收全部上行通道")
        self.all_channels.setChecked(True)
        self.all_channels.toggled.connect(lambda _: self._sync_channels_input())
        layout.addWidget(self.all_channels)
        self.channels = line_edit(placeholder="通道号，例如 0,1")
        layout.addWidget(self.channels)
        self.channels_hint = label("只读取这些通道；其它通道的目标缓冲区可能写满。", "muted", wrap=True)
        layout.addWidget(self.channels_hint)
        self.channel_info = label("", "mono")
        self.channel_info.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.channel_info.setToolTip("固件声明的通道：↑ 目标到主机，↓ 主机到目标")
        layout.addWidget(self.channel_info)
        layout.addWidget(divider())

        layout.addWidget(label("日志文件", "section"))
        self.record_text = QCheckBox("文本日志（.log，可直接阅读）")
        self.record_text.setToolTip(
            "与终端显示一致的文本：每行带日期、时间和通道，也记下发送的内容和状态变化"
        )
        self.record_raw = QCheckBox("原始数据（.jsonl）")
        self.record_raw.setToolTip(
            "每行一个事件：原始字节、解码文本和状态变化，便于程序分析。\n没有文本日志时，导出完整日志由它生成"
        )
        for box in (self.record_text, self.record_raw):
            box.setChecked(True)
            box.toggled.connect(lambda _: self._sync_record())
            layout.addWidget(box)
        record_row = QHBoxLayout()
        record_row.setSpacing(6)
        self.record_dir = line_edit(default_record_dir())
        self.record_dir.setToolTip("日志目录。文件名带采集开始时间和采集 ID，不会覆盖已有文件")
        self.record_browse = button("选择…", self._choose_record_dir)
        record_row.addWidget(self.record_dir, 1)
        record_row.addWidget(self.record_browse)
        layout.addLayout(record_row)
        limits = QGridLayout()
        limits.setHorizontalSpacing(8)
        limits.setVerticalSpacing(8)
        self.record_mb = line_edit("10", width=64)
        watch_bounded(self.record_mb, "每卷大小", 1, 1024)
        self.record_files = line_edit("0", width=64)
        watch_bounded(self.record_files, "保留卷数", 0, 100)
        self.record_free = line_edit("512", width=64)
        watch_bounded(self.record_free, "最低剩余空间", 0, MAX_FREE_MB)
        for row, (name, edit, unit, tip) in enumerate(
            (
                (
                    "每卷大小",
                    self.record_mb,
                    "MiB",
                    "每种文件写到这个大小后换新的一卷，文件名依次加 -002、-003…",
                ),
                ("保留卷数", self.record_files, "卷，0 为不限", "超过后删除本次采集最早的卷；0 表示从不删除"),
                (
                    "最低剩余空间",
                    self.record_free,
                    "MiB",  # The panel is narrow; what 0 means is in the tooltip.
                    "磁盘剩余空间低于这个值时停止写日志并提示，采集照常进行；0 表示不检查",
                ),
            )
        ):
            name_label = label(name, "field")
            name_label.setToolTip(tip)
            limits.addWidget(name_label, row, 0)
            limits.addWidget(edit, row, 1)
            limits.addWidget(label(unit, "muted"), row, 2)
        limits.setColumnStretch(2, 1)
        layout.addLayout(limits)
        self.record_hint = label(
            "开始采集即写入，不受显示过滤和清空影响。标题行“保存日志”关闭时，日志在下次开始采集或退出程序时删除。"
            "两种格式都不选则不写文件。",
            "muted",
            wrap=True,
        )
        layout.addWidget(self.record_hint)
        # The capture in view: what is written, where, and what went wrong. A path is one long word;
        # in a wrapping label it would widen the whole panel, so it is elided, full in its tooltip.
        self.record_status = label("", "hint", wrap=True)
        self.record_where = ElidedLabel("", "hint")
        self.record_where.setMinimumWidth(0)
        self.record_problem = label("", "danger", wrap=True)
        for widget in (self.record_status, self.record_where, self.record_problem):
            if isinstance(widget, QLabel) and widget.wordWrap():
                widget.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
            layout.addWidget(widget)
        layout.addWidget(divider())

        layout.addWidget(label("高级", "section"))
        advanced = QGridLayout()
        advanced.setHorizontalSpacing(8)
        advanced.setVerticalSpacing(8)
        self.poll = line_edit("20", width=64)
        watch_bounded(self.poll, "轮询间隔", 5, 1000)
        self.timeout = line_edit("10", width=64)
        watch_bounded(self.timeout, "查找超时", 0, 300)
        self.encoding = combo(editable=True)
        self.encoding.addItems(list(ENCODINGS))
        self.encoding.setToolTip("固件输出文本的编码。各通道分别解码，无法解码的字节显示为 �")
        advanced.addWidget(label("轮询间隔", "field"), 0, 0)
        advanced.addWidget(self.poll, 0, 1)
        advanced.addWidget(label("毫秒", "muted"), 0, 2)
        advanced.addWidget(label("查找超时", "field"), 1, 0)
        advanced.addWidget(self.timeout, 1, 1)
        advanced.addWidget(label("秒，0 为一直查找", "muted"), 1, 2)
        advanced.addWidget(label("文本编码", "field"), 2, 0)
        advanced.addWidget(self.encoding, 2, 1, 1, 2)
        advanced.setColumnStretch(2, 1)
        layout.addLayout(advanced)
        self.reconnect = QCheckBox("断线后自动重连同一探针")
        self.reconnect.setChecked(True)
        self.reconnect.setToolTip("每秒尝试一次，只使用原探针的完整序列号，以附加方式连接，不复位目标")
        layout.addWidget(self.reconnect)
        layout.addStretch(1)
        area.setWidget(body)
        outer.addWidget(area)
        self.settings_area = area
        self._settings_inputs = [
            self.locate,
            self.scan_start,
            self.scan_size,
            self.address,
            self.elf,
            self.elf_browse,
            self.use_program,
            self.all_channels,
            self.channels,
            self.record_text,
            self.record_raw,
            self.record_dir,
            self.record_browse,
            self.record_mb,
            self.record_files,
            self.record_free,
            self.poll,
            self.timeout,
            self.encoding,
            self.reconnect,
        ]
        return panel

    # --- capture settings ----------------------------------------------------------------------

    def _sync_locate(self) -> None:
        self.locate_pages.setCurrentIndex(self.locate.currentIndex())
        self._sync_elf_shortcut()
        self._planned_changed()

    def _planned_changed(self) -> None:
        if not self.snapshot.get("enabled"):
            self._show_state()

    def _sync_channels_input(self) -> None:
        for widget in (self.channels, self.channels_hint):
            widget.setVisible(not self.all_channels.isChecked())

    def _record_formats(self) -> bool:
        """Whether the next capture writes log files at all."""
        return self.record_text.isChecked() or self.record_raw.isChecked()

    def _sync_record(self) -> None:
        editable = self._record_formats() and not self.snapshot.get("enabled")
        for widget in (
            self.record_dir,
            self.record_browse,
            self.record_mb,
            self.record_files,
            self.record_free,
        ):
            widget.setEnabled(editable)
        self._sync_keep()

    def _sync_elf_shortcut(self) -> None:
        usable = self._program_file.lower().endswith(ELF_SUFFIXES)
        self.use_program.setVisible(usable)
        self.use_program.setToolTip(self._program_file if usable else "")

    def set_program_file(self, path: str) -> None:
        """The program page's firmware; an ELF there can also give the RTT symbol."""
        self._program_file = path or ""
        self._sync_elf_shortcut()

    def _use_program_file(self) -> None:
        if self._program_file:
            self.elf.setText(self._program_file)

    def set_elf(self, path: str) -> None:
        self.locate.setCurrentIndex(2)
        self.elf.setText(native_path(path))
        self.settings_button.setChecked(True)

    def _choose_elf(self) -> None:
        path, _ = QFileDialog.getOpenFileName(
            self, "选择包含 _SEGGER_RTT 的 ELF", self.elf.text(), "ELF 文件 (*.elf *.axf *.out);;所有文件 (*)"
        )
        if path:
            self.elf.setText(native_path(path))

    def _choose_record_dir(self) -> None:
        path = QFileDialog.getExistingDirectory(self, "选择 RTT 日志目录", self.record_dir.text())
        if path:
            self.record_dir.setText(native_path(path))

    def _planned_locate(self) -> str:
        mode = self.locate.currentIndex()
        if mode == 1:
            return f"控制块地址 {self.address.text().strip() or '未填写'}"
        if mode == 2:
            return f"ELF 符号 _SEGGER_RTT（{Path(self.elf.text().strip()).name or '未选择文件'}）"
        start = self.scan_start.text().strip()
        if start:
            return f"扫描 {start} 起 {self.scan_size.text().strip() or '?'} 字节"
        return "自动扫描 RAM"

    def start_params(self) -> dict:
        """Parameters for ``rtt_start``; raises ToolError with a message for the operator."""
        params: dict = {}
        mode = self.locate.currentIndex()
        if mode == 1:
            address = number(self.address.text(), "控制块地址")
            if address % 4:
                raise ToolError("控制块地址必须按 4 字节对齐")
            params["address"] = address
        elif mode == 2:
            path = self.elf.text().strip()
            if not path:
                raise ToolError("请选择包含 _SEGGER_RTT 符号的 ELF 文件")
            if not Path(path).is_file():
                raise ToolError(f"找不到 ELF 文件：{path}")
            params["elf"] = path
        else:
            start, size = self.scan_start.text().strip(), self.scan_size.text().strip()
            if bool(start) != bool(size):
                raise ToolError("扫描起始地址和长度需要同时填写；都留空则扫描全部 RAM")
            if start:
                params["scan_start"] = number(start, "扫描起始地址")
                params["scan_size"] = number(size, "扫描长度")
        if not self.all_channels.isChecked():
            parts = [part for part in re.split(r"[\s,，]+", self.channels.text().strip()) if part]
            if not parts or any(not part.isdigit() or int(part) > 15 for part in parts):
                raise ToolError("接收通道请填写 0 到 15 的通道号，用逗号分隔，例如 0,1")
            params["up_channels"] = list(dict.fromkeys(int(part) for part in parts))
        params["poll_interval_ms"] = bounded_text(self.poll.text(), "轮询间隔", 5, 1000)
        params["search_timeout_ms"] = bounded_text(self.timeout.text(), "查找超时", 0, 300) * 1000
        encoding = self.encoding.currentText().strip() or "utf-8"
        try:
            codecs.lookup(encoding)
        except LookupError as exc:
            raise ToolError(f"未知的文本编码：{encoding}") from exc
        params["encoding"] = encoding
        params["auto_reconnect"] = self.reconnect.isChecked()
        if self._record_formats():
            folder = self.record_dir.text().strip()
            if not folder:
                raise ToolError("请选择日志目录；不想写日志文件时，取消勾选两种日志格式")
            params["record_dir"] = folder_from(folder, default_record_dir())  # Relative: in the tool folder.
            params["record_keep"] = self._keep_wanted
            params["record_text"] = self.record_text.isChecked()
            params["record_raw"] = self.record_raw.isChecked()
            params["record_max_bytes"] = bounded_text(self.record_mb.text(), "每卷大小", 1, 1024) * MIB
            params["record_max_files"] = bounded_text(self.record_files.text(), "保留卷数", 0, 100)
            free = bounded_text(self.record_free.text(), "最低剩余空间", 0, MAX_FREE_MB)
            params["record_min_free_bytes"] = free * MIB
        return params

    def config_data(self) -> dict:
        """Capture settings as typed, for the project profile."""
        return {
            "locate": LOCATE_MODES[self.locate.currentIndex()],
            "address": self.address.text().strip(),
            "elf": self.elf.text().strip(),
            "scan_start": self.scan_start.text().strip(),
            "scan_size": self.scan_size.text().strip(),
            "all_channels": self.all_channels.isChecked(),
            "channels": self.channels.text().strip(),
            "poll_ms": self.poll.text().strip(),
            "timeout_s": self.timeout.text().strip(),
            "encoding": self.encoding.currentText().strip(),
            "auto_reconnect": self.reconnect.isChecked(),
            "record_text": self.record_text.isChecked(),
            "record_raw": self.record_raw.isChecked(),
            "record_keep": self._keep_wanted,
            # "" for the default folder, relative inside the tool folder: it follows when the tool moves.
            "record_dir": saved_dir(self.record_dir.text(), default_record_dir()),
            "record_mb": self.record_mb.text().strip(),
            "record_files": self.record_files.text().strip(),
            "record_free_mb": self.record_free.text().strip(),
        }

    def apply_config(self, data) -> None:
        """Apply saved settings. Values of the wrong type are skipped, so older profiles still load."""
        if not isinstance(data, dict):
            return
        if data.get("locate") in LOCATE_MODES:
            self.locate.setCurrentIndex(LOCATE_MODES.index(data["locate"]))
        texts = {
            "address": self.address,
            "elf": self.elf,
            "scan_start": self.scan_start,
            "scan_size": self.scan_size,
            "channels": self.channels,
            "poll_ms": self.poll,
            "timeout_s": self.timeout,
            "record_mb": self.record_mb,
            "record_files": self.record_files,
            "record_free_mb": self.record_free,
        }
        required = {"poll_ms", "timeout_s", "record_mb", "record_files", "record_free_mb"}
        # Profiles from before log files were always written: their "record" switch (off by default)
        # is gone, and their volume count meant "delete older volumes beyond 5", now 0 = never.
        if "record_text" not in data:
            texts.pop("record_files")
        for key, edit in texts.items():
            value = data.get(key)
            if isinstance(value, str) and (value or key not in required):
                edit.setText(value)
        folder = data.get("record_dir")
        if isinstance(folder, str):
            legacy = Path(folder).is_absolute() and Path(folder) == _legacy_record_dir()
            # The former automatic default becomes today's; explicit custom folders are kept.
            self.record_dir.setText(native_path(folder_from("" if legacy else folder, default_record_dir())))
        if isinstance(data.get("encoding"), str) and data["encoding"]:
            self.encoding.setCurrentText(data["encoding"])
        for key, box in (
            ("all_channels", self.all_channels),
            ("auto_reconnect", self.reconnect),
            ("record_text", self.record_text),
            ("record_raw", self.record_raw),
        ):
            if isinstance(data.get(key), bool):
                box.setChecked(data[key])
        if isinstance(data.get("record_keep"), bool) and not self.record_live():
            self._keep_wanted = data["record_keep"]
        self._sync_locate()
        self._sync_channels_input()
        self._sync_record()

    def view_data(self) -> dict:
        """View preferences for the local settings, not the project profile."""
        return {
            "settings": self._settings_wanted,
            "timestamps": self.time_button.isChecked(),
            "hex": self.hex_button.isChecked(),
            "send_hex": self.send_mode.currentIndex() == 1,
            "line_ending": self.ending.currentText(),
            "history": self.input.history[-MAX_RECALL:],
            "font_size": self.terminal.font_size,
        }

    def apply_view(self, data) -> None:
        if not isinstance(data, dict):
            return
        if type(data.get("font_size")) is int:  # Not bool, which is an int too.
            self.set_font_size(data["font_size"])
        if isinstance(data.get("settings"), bool):
            self._settings_wanted = data["settings"]
            self._show_settings(self._settings_wanted and not self._narrow)
        for key, item in (("timestamps", self.time_button), ("hex", self.hex_button)):
            if isinstance(data.get(key), bool):
                item.setChecked(data[key])
        if isinstance(data.get("send_hex"), bool):
            self.send_mode.setCurrentIndex(1 if data["send_hex"] else 0)
        index = self.ending.findText(str(data.get("line_ending", "")))
        if index >= 0:
            self.ending.setCurrentIndex(index)
        history = data.get("history")
        if isinstance(history, list):
            self.input.history = [item for item in history if isinstance(item, str) and item][-MAX_RECALL:]
            self.input.remember("")

    # --- capture state -------------------------------------------------------------------------

    def set_snapshot(self, snapshot: dict) -> None:
        """Show a state snapshot from an ``rtt_state``/``rtt_channels`` event or a command result."""
        self.flush()  # Data that arrived before this state belongs above its notes.
        previous, self.snapshot = self.snapshot, dict(snapshot)
        stream = snapshot.get("stream_id") or ""
        if stream and stream != (previous.get("stream_id") or ""):
            self.transcript.reset_stream()
            self._binding = ()
            self._queue_note(f"开始采集 · {locate_text(snapshot.get('config'))}", "info")
        if "rx_bytes" in snapshot:
            self.rx_bytes = int(snapshot.get("rx_bytes") or 0)
            self.tx_bytes = int(snapshot.get("tx_bytes") or 0)
        key = (
            stream,
            snapshot.get("state", "stopped"),
            snapshot.get("reason", ""),
            snapshot.get("generation", 0),
        )
        if key != self._announced:
            self._announced = key
            self._announce(snapshot)
        enabled = bool(snapshot.get("enabled"))
        for widget in self._settings_inputs:
            widget.setEnabled(not enabled)
        self._sync_record()
        self.lock_note.setVisible(enabled)
        self._show_state()
        self._show_channels()
        self._show_record()
        self._sync_send()
        self._update_counters()

    def worker_stopped(self) -> None:
        """The worker exited: whatever it was capturing has ended.

        Its log files can no longer change hands: kept ones stay listed, for opening and export.
        Unkept ones are gone (a worker that exits deletes them) or go with the next start.
        """
        self._halted = False
        self._keep_pending = False
        snapshot = {**self.snapshot, "record_path": "", "recording": False}
        if not snapshot.get("record_keep", True):
            snapshot.update(record_files=[], record_error="", record_bytes=0)
        if snapshot.get("enabled") or snapshot.get("state") != "stopped":
            snapshot.update(state="stopped", enabled=False, reason="worker_exit")
        self.set_snapshot(snapshot)

    def _announce(self, snapshot: dict) -> None:
        state, reason = snapshot.get("state", "stopped"), snapshot.get("reason", "")
        error = snapshot.get("error") or ""
        # A flash pauses capture once per command (check, then write); say so once per operation.
        operation, self._operation = self._operation, reason in ("operation", "operation_complete")
        if state == "running":
            self._clear_state_banner()
            self.transcript.reset_stream()  # Rebound: the firmware may have restarted mid-line.
            up, down = snapshot.get("up_channels") or [], snapshot.get("down_channels") or []
            address = hex_address(snapshot.get("address") or 0)
            layout = (address, tuple(map(channel_label, up)), tuple(map(channel_label, down)))
            generation = snapshot.get("generation", 0)
            channels = f"上行 {channel_names(up)} · 下行 {channel_names(down)}"
            if layout == self._binding:
                text = f"已重新找到控制块 {address}（第 {generation} 次定位）"
            elif self._binding:
                text = f"控制块已变化：{address} · {channels}（第 {generation} 次定位）"
            else:
                text = f"已找到控制块 {address} · {channels}"
            self._binding = layout
            self._queue_note(text, "success")
        elif state == "searching":
            self._clear_state_banner()
            if reason in SEARCH_NOTES:
                self._queue_note(*SEARCH_NOTES[reason])
        elif state == "paused":
            if reason == "operation":
                if not operation:
                    self._queue_note("前台操作进行中，暂停采集", "debug")
            elif reason == "operation_failed":
                self._queue_note("前台操作失败或已取消，采集保持暂停；不会自动让 CPU 运行", "warning")
                self._state_message(
                    "warning",
                    "采集保持暂停",
                    "前台操作失败或已取消。确认目标状态后点击「恢复采集」重新查找控制块；这不会让 CPU 运行。",
                )
            elif reason == "resume_failed":
                self._queue_note(f"自动恢复采集失败：{error}", "error")
                self._state_message("error", "自动恢复采集失败", f"{error}\n可以点击「恢复采集」重试。")
            else:
                self._queue_note(
                    "已暂停采集。CPU 继续运行，目标缓冲区写满后新的输出可能丢失或阻塞固件", "warning"
                )
        elif state == "disconnected":
            if reason == "transport_lost":
                auto = (snapshot.get("config") or {}).get("auto_reconnect")
                waiting = "；每秒尝试重连同一探针" if auto else "；未开启自动重连"
                self._queue_note(f"探针连接中断：{error or '传输失败'}{waiting}", "warning")
            elif reason == "waiting_for_same_probe":
                self._queue_note(f"等待同一探针重新连接：{error}", "warning")
        elif state == "error":
            title = "未找到 RTT 控制块" if reason == "search_timeout" else "RTT 采集出错"
            self._queue_note(f"{title}：{error}", "error")
            self._state_message(
                "error", title, f"{error}\n检查定位设置后点击「恢复采集」重试，或停止后修改设置。"
            )
        elif state == "stopped" and reason:
            self._clear_state_banner()
            self._queue_note(STOP_NOTES.get(reason, "采集已停止"), "info")

    def show_banner(self, level: str, title: str, body: str = "") -> None:
        super().show_banner(level, title, body)
        self._state_banner = False

    def clear_banner(self) -> None:
        super().clear_banner()
        self._state_banner = False

    def _state_message(self, level: str, title: str, body: str) -> None:
        """A banner that belongs to a capture state; it goes away when the state recovers."""
        self.show_banner(level, title, body)
        self._state_banner = True

    def _clear_state_banner(self) -> None:
        if self._state_banner:
            self.clear_banner()

    def _show_state(self) -> None:
        snapshot = self.snapshot
        state, reason = snapshot.get("state", "stopped"), snapshot.get("reason", "")
        error = snapshot.get("error") or ""
        config = snapshot.get("config") or {}
        title, level = STATES.get(state, (state, "neutral"))
        if state == "stopped":
            if snapshot.get("stream_id"):
                title = "已停止"
            detail = f"下次开始：{self._planned_locate()} · 未连接时以附加方式连接，不复位、不暂停目标"
        elif state == "searching":
            detail = f"{locate_text(config)} · 等待固件初始化 RTT"
        elif state == "running":
            up, down = snapshot.get("up_channels") or [], snapshot.get("down_channels") or []
            detail = f"控制块 {hex_address(snapshot.get('address') or 0)} · 上行 {len(up)} 个 / 下行 {len(down)} 个通道"
            if config.get("up_channels"):
                detail += f" · 只接收 {', '.join(map(str, config['up_channels']))}"
            if snapshot.get("generation", 0) > 1:
                detail += f" · 第 {snapshot['generation']} 次定位"
        elif state == "paused":
            detail = {
                "operation": "前台操作进行中，完成后自动恢复",
                "operation_failed": "前台操作失败或已取消，需要手动恢复采集",
                "resume_failed": f"自动恢复失败：{error}",
            }.get(reason, "已停止读取目标缓冲区；CPU 继续运行")
        elif state == "disconnected":
            waiting = (
                "等待同一探针重新连接" if config.get("auto_reconnect") else "探针连接中断，未开启自动重连"
            )
            detail = waiting + (f"（{error}）" if error else "")
        else:
            detail = error or "采集出错"
        self.state_dot.set_level(level)
        self.state_title.setText(title)
        self.state_detail.setText(detail)
        self.target_button.setVisible(bool(snapshot.get("enabled")) and self._halted)

    def _show_channels(self) -> None:
        snapshot = self.snapshot
        up = snapshot.get("up_channels") or []
        down = snapshot.get("down_channels") or []
        config = snapshot.get("config") or {}
        if up:  # Keep the last known list while stopped, so earlier output can still be filtered.
            self.tabs.set_channels(up, set(config["up_channels"]) if config.get("up_channels") else None)
        key = tuple((c["index"], channel_label(c), bool(c.get("active"))) for c in down)
        if down and key != self._down_key:
            self._down_key = key
            self.down.blockSignals(True)
            self.down.clear()
            for channel in down:
                self.down.addItem(channel_label(channel), channel["index"])
                if not channel.get("active"):
                    self.down.model().item(self.down.count() - 1).setEnabled(False)
            usable = [i for i in range(self.down.count()) if self.down.model().item(i).isEnabled()]
            wanted = self.down.findData(self._down_choice)
            self.down.setCurrentIndex(wanted if wanted in usable else usable[0] if usable else -1)
            self.down.blockSignals(False)
        if up or down:
            rows = [
                f"{arrow}{c['index']:<2} {str(c.get('name') or '—')[:12]:<12} "
                f"{human_size(int(c.get('size') or 0)):>8}{'' if c.get('active') else '  未启用'}"
                for arrow, channels in (("↑", up), ("↓", down))
                for c in channels
            ]
            self.channel_info.setText("\n".join(rows))
        self.channel_info.setVisible(bool(self.channel_info.text()))

    def _down_chosen(self, _index: int) -> None:
        self._down_choice = self.down.currentData()
        self._sync_send()

    def _record_folder(self) -> str:
        files = self.snapshot.get("record_files") or []
        folder = str(self.snapshot.get("record_path") or "") or (str(Path(files[-1]).parent) if files else "")
        return native_path(folder)

    def _show_record(self) -> None:
        """The log files of the capture in view: the header indicator and the settings panel's status."""
        snapshot = self.snapshot
        files = [native_path(str(path)) for path in snapshot.get("record_files") or []]
        error = str(snapshot.get("record_error") or "")
        recording = bool(snapshot.get("recording"))
        capturing = bool(snapshot.get("enabled"))
        keep = bool(snapshot.get("record_keep", True))
        size = human_size(int(snapshot.get("record_bytes") or 0))
        status = ""
        if files and recording:
            status = f"正在写入 · {size} · " + self._say(
                "保存" if keep else "不保存：停止后、下次开始前仍可改为保存"
            )
            self._record_label = (f"记录中 · {size}", size)
            look = ("alert", "warning") if error else ("record", "danger")
            heading = "正在写入："
        elif files:
            if capturing:  # The files stopped; capture goes on.
                status = f"记录已停止 · {size}"
                self._record_label = (status, size)
            else:
                status = self._say(
                    f"上次采集 · {size} · " + ("已保存" if keep else "未保存：下次开始采集或退出程序时删除")
                )
                self._record_label = (f"日志 · {size}", size)
            look = ("alert", "warning") if error else ("folder", "text_secondary")
            heading = "日志文件：" if keep or capturing else "日志文件（未保存）："
        elif error:  # Nothing was written, for example for lack of disk space.
            self._record_label = ("记录已停止", "")
            look, heading = ("alert", "warning"), ""
        else:
            self._record_label, look, heading = ("", ""), None, ""
        self.record_status.setText(status)
        self.record_status.setVisible(bool(status))
        self.record_where.setText(self._record_folder() if files else "")
        self.record_where.setVisible(bool(files))
        problem = ""
        if error:
            # While still writing, an error is a rename that failed; the worker retries when it stops.
            problem = self._say("保存状态未能更新，停止采集时重试：" if recording else "记录出错：") + error
        self.record_problem.setText(re.sub(r"([\\/])", "\\1\u200b", problem))  # Paths may wrap.
        self.record_problem.setVisible(bool(problem))
        self.record_button.setVisible(look is not None)
        if look is not None:
            icons.rebind(self.record_button, *look)
        tip = [heading, *files] if files else []
        if error:
            tip += ["", ("保存状态未能更新：" if recording else "记录出错：") + error]
        if files:
            tip += ["", "点击打开所在文件夹"]
        self.record_button.setToolTip("\n".join(tip).strip())
        self._sync_export()

    def _open_record_dir(self) -> None:
        folder = self._record_folder() or self.record_dir.text().strip()
        if folder and Path(folder).is_dir():
            QDesktopServices.openUrl(QUrl.fromLocalFile(folder))

    # --- keeping the log files -----------------------------------------------------------------

    def record_live(self) -> bool:
        """The capture in view has log files whose keeping can still change (until the next start)."""
        return bool(self.snapshot.get("record_path")) and bool(self.snapshot.get("record_files"))

    def _keep_clicked(self, checked: bool) -> None:
        if self.record_live():
            self._keep_pending = True  # The worker renames the files; its answer sets the switch.
            self._sync_keep()
            self.keep_requested.emit(checked)
        else:
            self._keep_wanted = checked
            self._sync_keep()

    def keep_done(self) -> None:
        """The keep request finished, failed or never ran: show what the worker reports."""
        self._keep_pending = False
        self._sync_keep()

    def set_keep_allowed(self, allowed: bool) -> None:
        """Whether a keep request can go to the worker now; other commands go first."""
        if allowed != self._keep_allowed:
            self._keep_allowed = allowed
            self._sync_keep()

    def _sync_keep(self) -> None:
        live = self.record_live()
        if live and not self._keep_pending:
            self._keep_wanted = bool(self.snapshot.get("record_keep", True))  # The next start follows.
        if not self._keep_pending:
            self.keep_button.setChecked(self._keep_wanted)
        if self._keep_pending:
            usable, tip = False, "正在更改日志保存…"
        elif live:
            usable = self._keep_allowed
            tip = KEEP_TIPS[True, self._keep_wanted]
            if not usable:
                tip += "\n其它操作完成后可以切换"
        elif self.snapshot.get("enabled"):
            usable, tip = False, "本次采集没有写日志文件"
        elif not self._record_formats():
            usable, tip = False, "采集设置中没有选择日志格式，不写日志文件"
        else:
            usable, tip = True, KEEP_TIPS[False, self._keep_wanted]
        self.keep_button.setEnabled(usable)
        self.keep_button.setToolTip(self._say(tip))

    def set_target(self, connected: bool, state: str) -> None:
        """Target CPU state from the window; a halted CPU prints nothing, so say so."""
        self._halted = connected and str(state).upper() == "HALTED"
        self.target_button.setVisible(bool(self.snapshot.get("enabled")) and self._halted)
        self._sync_header()

    def set_actions(self, *, start: bool, stop: bool, pause: bool, resume: bool) -> None:
        enabled = bool(self.snapshot.get("enabled"))
        resuming = self.snapshot.get("state") in ("paused", "error")
        self.start_button.setVisible(not enabled)
        self.start_button.setEnabled(start)
        self.stop_button.setVisible(enabled)
        self.stop_button.setEnabled(stop)
        self.pause_button.setVisible(enabled)
        self.pause_button.setEnabled(resume if resuming else pause)
        text = "恢复采集" if resuming else "暂停采集"
        if self._pause_label != text:
            self._pause_label = text
            if self.pause_button.text():  # Empty: the narrowest header, which shows the icon only.
                self.pause_button.setText(text)
            self.pause_button.setAccessibleName(text)
            glyph = "play" if resuming else "pause"
            icons.rebind(self.pause_button, glyph, icons.CONTROL_ROLES[glyph])
            self.pause_button.setToolTip(PAUSE_TIPS[resuming])
        self._sync_header()

    def _pause_or_resume(self) -> None:
        if self.snapshot.get("state") in ("paused", "error"):
            self.resume_requested.emit()
        else:
            self.pause_requested.emit()

    # --- incoming data -------------------------------------------------------------------------

    def handle_event(self, event: dict) -> None:
        """Data, gaps and warnings of the current stream."""
        kind = event.get("event")
        if kind == "rtt_data":
            try:
                data = base64.b64decode(event.get("data_b64") or "", validate=True)
            except (binascii.Error, ValueError):
                data = b""
            self.rx_bytes += len(data)
            self._queue.append(("data", event, data))
            self._schedule()
        elif kind == "rtt_gap":
            dropped = int(event.get("dropped_bytes") or 0)
            self.rx_bytes += dropped
            self._queue_note(
                f"界面来不及显示，跳过 {event.get('dropped_events', 0)} 包（约 {human_size(dropped)}）；"
                "记录文件不受影响",
                "warning",
            )
        elif kind == "rtt_warning":
            # About the log files; the rtt_record event that follows carries their new state.
            message = str(event.get("message") or "RTT 日志告警")
            self._queue_note(message, "warning")
            self.show_banner("warning", "日志文件告警", message)

    def note(self, text: str, level: str = "info") -> None:
        """A tool message in the terminal, for example about data that was not sent."""
        self._queue_note(text, level)

    def _queue_note(self, text: str, level: str) -> None:
        self._queue.append(("note", text, level, local_now()))
        self._schedule()

    def _schedule(self) -> None:
        if not self._flush_timer.isActive():
            self._flush_timer.start()

    def flush(self) -> None:
        """Render everything received so far."""
        self._flush_timer.stop()
        self._flush()

    def _flush(self) -> None:
        items, self._queue = self._queue, []
        if not items:
            return
        changes: list = []
        for item in items:
            if item[0] == "data":
                _, event, data = item
                time = received_time(event.get("received_at"))
                channel = int(event.get("channel") or 0)
                changes += self.transcript.receive(channel, str(event.get("text") or ""), data, time)
                if event.get("decode_error"):
                    changes += self.transcript.note(
                        f"通道 {channel} 无法按所选编码解码：{event['decode_error']}", "error", time
                    )
            elif item[0] == "note":
                changes += self.transcript.note(item[1], item[2], item[3])
            else:
                _, channel, text, data, time = item
                changes += self.transcript.sent(channel, text, data, time)
        self._update_counters()
        if self.freeze_button.isChecked():
            shown = "packet" if self.terminal.hex else "append"
            self._held += sum(1 for op, entry in changes if op == shown and self.terminal.visible(entry))
            self._show_held()
        else:
            self.terminal.apply(changes)

    def _update_counters(self) -> None:
        self.counters.setText(f"接收 {human_size(self.rx_bytes)} · 发送 {human_size(self.tx_bytes)}")
        self._sync_header()  # Longer counters may no longer fit; measured only when their width changes.

    def add_tx(self, count: int) -> None:
        self.tx_bytes += count
        self._update_counters()

    # --- view controls -------------------------------------------------------------------------

    def _focus_filter(self) -> None:
        self.filter.setFocus()
        self.filter.selectAll()

    def set_font_size(self, size: int) -> None:
        """Terminal text size in px, within FONT_MIN..FONT_MAX: smaller text shows more lines."""
        size = max(FONT_MIN, min(FONT_MAX, int(size)))
        if size != self.terminal.font_size:
            self.terminal.set_font_size(size)
        self.zoom_in_action.setEnabled(size < FONT_MAX)
        self.zoom_out_action.setEnabled(size > FONT_MIN)
        self.zoom_reset_action.setEnabled(size != FONT_DEFAULT)

    def zoom(self, steps: int) -> None:
        self.set_font_size(self.terminal.font_size + steps)

    def _rebuild(self) -> None:
        self.flush()
        self.terminal.rebuild()
        if self.freeze_button.isChecked():  # The view now shows everything up to here.
            self._held = 0
            self._show_held()

    def _channel_changed(self, value) -> None:
        self.terminal.channel = value
        self._rebuild()

    def _apply_filter(self) -> None:
        self.terminal.needle = self.filter.text().strip()
        self._rebuild()

    def _time_toggled(self, on: bool) -> None:
        self.terminal.timestamps = on
        self._rebuild()

    def _hex_toggled(self, on: bool) -> None:
        self.terminal.hex = on
        self.filter.setEnabled(not on)
        self.filter.setPlaceholderText("HEX 视图不过滤" if on else "过滤（Ctrl+F）")
        self.filter.setToolTip(FILTER_TIPS[on])
        self._rebuild()

    def _follow_changed(self, follow: bool) -> None:
        self.follow_button.blockSignals(True)
        self.follow_button.setChecked(follow)
        self.follow_button.blockSignals(False)

    def _freeze_toggled(self, on: bool) -> None:
        self._held = 0
        if on:
            self.flush()
            self._show_held()
        else:
            self.terminal.set_hold("")
            self._rebuild()

    def _show_held(self) -> None:
        held = f" · 新增 {self._held} 行" if self._held else ""
        self.terminal.set_hold(f"显示已暂停{held} · 点击继续")

    def clear_view(self) -> None:
        self.flush()
        self.transcript.clear()
        self._held = 0
        self.terminal.rebuild()
        if self.freeze_button.isChecked():
            self._show_held()

    def visible_text(self) -> str:
        """The lines the view shows (same channel and filter), for copying and export."""
        self.flush()
        terminal = self.terminal
        if terminal.hex:
            lines = self.transcript.hex_lines(terminal.channel, terminal.timestamps, terminal.channel is None)
        else:
            lines = self.transcript.lines(
                terminal.channel, terminal.needle, terminal.timestamps, terminal.channel is None
            )
        return "\n".join(lines)

    def copy_view(self) -> None:
        QApplication.clipboard().setText(self.visible_text())

    def export_view(self) -> None:
        name = f"rtt-{datetime.now():%Y%m%d-%H%M%S}-view.log"
        path, _ = QFileDialog.getSaveFileName(self, "导出当前视图", name, "文本文件 (*.log *.txt)")
        if path:
            self.export_to(path)

    def export_to(self, path: str) -> bool:
        try:
            Path(path).write_text(self.visible_text() + "\n", encoding="utf-8")
        except OSError as exc:
            self.show_banner("error", "导出失败", str(exc))
            return False
        self.show_banner(
            "success",
            "已导出当前视图",
            f"{native_path(path)}\n只包含当前视图（受通道、过滤和清空影响）；全部内容请用“⋯ → 导出完整日志”。",
        )
        return True

    def _sync_export(self) -> None:
        files = bool(self.snapshot.get("record_files"))
        self.export_full_action.setEnabled(files and not self._exporting)
        if self._exporting:
            tip = "正在导出…"
        elif files:
            tip = "从采集开始到现在的全部内容，合并为一个文本文件；没有文本日志时由原始数据生成"
        else:
            tip = "本次采集没有日志文件：在采集设置中选择日志格式后开始采集"
        self.export_full_action.setToolTip(self._say(tip))

    def export_full(self) -> None:
        files = [str(path) for path in self.snapshot.get("record_files") or []]
        if not files or self._exporting:
            return
        suggested = str(Path(self._record_folder()) / export_name(files))
        path, _ = QFileDialog.getSaveFileName(self, "导出完整日志", suggested, "文本文件 (*.log *.txt)")
        if path:
            self.export_full_to(path)

    def export_full_to(self, path: str) -> bool:
        """Start writing the capture's complete log to ``path``; a banner reports the result."""
        files = [str(item) for item in self.snapshot.get("record_files") or []]
        if not files or self._exporting:
            return False
        self._exporting = True
        self._export_target = (path, bool(self.snapshot.get("recording")))
        self._sync_export()
        self._export_job.start(files, path, self._export_target[1])
        return True

    def _export_finished(self, result) -> None:
        path, live = self._export_target
        self._exporting = False
        self._sync_export()
        if not isinstance(result, Exported):
            self.show_banner("error", "导出完整日志失败", str(result))
            return
        if result.source == "jsonl":
            source = "由原始数据（.jsonl）生成"
        else:
            source = f"合并 {result.volumes} 卷文本日志" if result.volumes > 1 else "来自文本日志"
        notes = [native_path(path), f"{result.lines:,} 行 · {source}"]
        if result.first > 1:
            notes.append(f"最早的 {result.first - 1} 卷已按“保留卷数”删除，不在其中")
        if live:
            notes.append(self._say("采集仍在进行：包含到导出时为止写入的内容"))
        self.show_banner("success", "已导出完整日志", "\n".join(notes))

    # --- sending -------------------------------------------------------------------------------

    def _send_mode_changed(self, index: int) -> None:
        hex_mode = index == 1
        self.ending.setVisible(not hex_mode)
        self.input.setPlaceholderText(
            "十六进制字节，例如 01 02 A0 FF" if hex_mode else "输入文本，Enter 发送"
        )
        self._check_input()

    def _check_input(self) -> None:
        hex_mode = self.send_mode.currentIndex() == 1
        problem = ""
        if hex_mode and self.input.text().strip():
            try:
                parse_hex(self.input.text())
            except ToolError as exc:
                problem = str(exc)
        set_prop(self.input, "invalid", bool(problem))
        self.input.setToolTip(problem or "Enter 发送；↑ ↓ 调出最近发送的内容")

    def _sync_send(self) -> None:
        running = self.snapshot.get("state") == "running"
        channel = self.down.currentData()
        self.send_button.setEnabled(running and channel is not None)
        self.down.setEnabled(self.down.count() > 0)
        if not running:
            tip = "采集处于“接收中”时才能发送"
        elif channel is None:
            tip = "固件没有可用的下行通道"
        else:
            tip = f"写入下行通道 {channel}（Enter）"
        self.send_button.setToolTip(tip)

    def _send(self) -> None:
        if not self.send_button.isEnabled():
            return
        channel = self.down.currentData()
        text = self.input.text()
        try:
            if self.send_mode.currentIndex() == 1:
                data = parse_hex(text)
                echo = (
                    "HEX " + " ".join(f"{byte:02X}" for byte in data[:64]) + (" …" if len(data) > 64 else "")
                )
            else:
                payload = text + (self.ending.currentData() or "")
                if not payload:
                    return
                encoding = (self.snapshot.get("config") or {}).get("encoding") or "utf-8"
                try:
                    data = payload.encode(encoding)
                except UnicodeEncodeError as exc:
                    raise ToolError(f"当前文本编码 {encoding} 无法表示输入的字符") from exc
                echo = text or "（只发送换行）"
            if len(data) > MAX_SEND:
                raise ToolError(f"一次最多发送 {MAX_SEND:,} 字节，当前为 {len(data):,} 字节")
            if self._pending + len(data) > MAX_PENDING:
                raise ToolError("待写入的数据已超过 1 MiB。请等目标读取后再发送，或取消待写入的数据")
        except ToolError as exc:
            self.show_banner("error", "无法发送", str(exc))
            return
        self.input.remember(text)
        self.input.clear()
        self._queue.append(("sent", channel, echo, data, local_now()))
        self._schedule()
        self.send_requested.emit(channel, data)

    def set_pending(self, count: int) -> None:
        """Bytes accepted for sending that the target has not read yet."""
        self._pending = count
        if not count:
            self._pending_timer.stop()
            self.pending_label.hide()
            self.cancel_send.hide()
        elif not self.pending_label.isHidden():
            self._show_pending()
        elif not self._pending_timer.isActive():
            self._pending_timer.start()  # Most writes finish at once; only a waiting queue is shown.

    def _show_pending(self) -> None:
        if self._pending:
            self.pending_label.setText(f"待写入 {human_size(self._pending)}")
            self.pending_label.setToolTip("目标的下行缓冲区已满；剩余字节会在固件读取后继续写入")
            self.pending_label.show()
            self.cancel_send.show()


# --- its own window ---------------------------------------------------------------------------


class RttWindow(QWidget):
    """The RTT page in a window of its own, for a second screen or beside the IDE.

    It has no owner, so it keeps its own taskbar entry and stays open when the main window is
    minimised. Closing it does not stop capture: the main window takes the page back.
    """

    closed = Signal()
    flash_requested = Signal()

    def __init__(self, title: str):
        super().__init__(None, Qt.WindowType.Window)
        self.setObjectName("rttWindow")
        self.setWindowTitle(title)
        self.setMinimumSize(720, 480)  # The send bar's controls still fit side by side.
        self.resize(1100, 760)
        self.setAcceptDrops(True)
        self.page: RttPage | None = None
        self._layout = QVBoxLayout(self)
        self._layout.setContentsMargins(0, 0, 0, 0)
        # F5 flashes the selected firmware from here too, to watch the new firmware start.
        QShortcut(QKeySequence("F5"), self).activated.connect(self.flash_requested.emit)

    def put(self, page: RttPage) -> None:
        self.page = page
        self._layout.addWidget(page)
        page.show()

    def take(self) -> RttPage | None:
        page, self.page = self.page, None
        if page is not None:
            self._layout.removeWidget(page)
        return page

    def closeEvent(self, event) -> None:  # noqa: N802
        super().closeEvent(event)
        self.closed.emit()

    # An ELF dropped anywhere on the window gives the control block symbol, as on the page itself.

    def _dropped_elf(self, event) -> str:
        urls = event.mimeData().urls()
        if (
            self.page is None
            or not self.page.accepts_elf
            or self.page.snapshot.get("enabled")
            or len(urls) != 1
            or not urls[0].isLocalFile()
        ):
            return ""
        path = native_path(urls[0].toLocalFile())
        return path if path.lower().endswith(ELF_SUFFIXES) else ""

    def dragEnterEvent(self, event) -> None:  # noqa: N802
        if self._dropped_elf(event):
            event.acceptProposedAction()

    def dropEvent(self, event) -> None:  # noqa: N802
        path = self._dropped_elf(event)
        if path:
            self.page.set_elf(path)
            event.acceptProposedAction()


class RttPlaceholder(QWidget):
    """Stands in the main window for a terminal page while it has a window of its own."""

    show_requested = Signal()
    dock_requested = Signal()
    mode_requested = Signal(str)  # The "RTT / 串口" switch, as on the pages.

    def __init__(
        self,
        parent=None,
        name: str = "RTT 终端",
        note: str = "采集照常进行。关闭那个窗口，终端会回到这里。",
        mode: str = "rtt",
    ):
        super().__init__(parent)
        self.setObjectName("rttPlaceholder")
        self.mode = mode
        outer = QVBoxLayout(self)
        outer.setContentsMargins(28, 22, 28, 22)
        top = QHBoxLayout()
        self.mode_switch = Segmented(["RTT", "串口"])
        self.mode_switch.layout().setContentsMargins(2, 2, 2, 2)
        self.mode_switch.setCurrentIndex(0 if mode == "rtt" else 1)
        self.mode_switch.changed.connect(self._mode_clicked)
        top.addWidget(self.mode_switch)
        top.addStretch(1)
        outer.addLayout(top)
        outer.addStretch(2)
        mark = QLabel()
        icons.bind(mark, "popout", "text_muted", size=40)
        outer.addWidget(mark, 0, Qt.AlignmentFlag.AlignHCenter)
        outer.addSpacing(10)
        title = label(f"{name}在独立窗口中", "name")
        outer.addWidget(title, 0, Qt.AlignmentFlag.AlignHCenter)
        note = label(note, "muted")
        outer.addWidget(note, 0, Qt.AlignmentFlag.AlignHCenter)
        outer.addSpacing(14)
        actions = QHBoxLayout()
        actions.setSpacing(8)
        actions.addStretch(1)
        self.show_button = button("显示窗口", self.show_requested.emit, variant="primary", icon_name="popout")
        self.dock_button = button("放回主窗口", self.dock_requested.emit, icon_name="dock")
        actions.addWidget(self.show_button)
        actions.addWidget(self.dock_button)
        actions.addStretch(1)
        outer.addLayout(actions)
        outer.addStretch(3)

    def _mode_clicked(self, index: int) -> None:
        mode = "rtt" if index == 0 else "serial"
        if mode != self.mode:
            self.mode_switch.blockSignals(True)
            self.mode_switch.setCurrentIndex(0 if self.mode == "rtt" else 1)
            self.mode_switch.blockSignals(False)
            self.mode_requested.emit(mode)
