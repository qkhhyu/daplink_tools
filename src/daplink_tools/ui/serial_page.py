"""Serial terminal page (docs/serial-api.md#界面): one port of the worker, built on the RTT terminal page.

It shares the RTT page's terminal, filter, HEX view, time stamps, send bar, log files, export and its own
window; the port list, the line settings and the opening are its own. Like the other pages it never talks
to the worker: MainWindow sends the ``serial_*`` requests and passes the serial events here.
"""

from __future__ import annotations

import base64
import binascii
import codecs
from pathlib import Path

from PySide6.QtCore import Qt, Signal
from PySide6.QtGui import QIntValidator
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QFileDialog,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QScrollArea,
    QVBoxLayout,
    QWidget,
)

from daplink_tools.core.models import ToolError
from daplink_tools.paths import default_serial_dir, folder_from, saved_dir
from daplink_tools.serialport.textlog import settings_text, state_note

from . import icons
from .rtt_page import (
    MAX_FREE_MB,
    MAX_SEND,
    MIB,
    SETTINGS_WIDTH,
    RttPage,
    bounded_text,
    local_now,
    parse_hex,
    watch_bounded,
)
from .widgets import (
    Dot,
    ElidedLabel,
    button,
    combo,
    divider,
    human_size,
    label,
    line_edit,
    native_path,
    set_prop,
    vline,
)

BAUD_RATES = (9600, 19200, 38400, 57600, 115200, 230400, 460800, 921600, 1000000, 2000000, 3000000)
BYTESIZES = (8, 7, 6, 5)
PARITIES = (("无", "none"), ("偶校验", "even"), ("奇校验", "odd"), ("标记", "mark"), ("空格", "space"))
STOPBITS = (("1", 1), ("1.5", 1.5), ("2", 2))
FLOW_CONTROLS = (("无", "none"), ("RTS/CTS", "rtscts"), ("XON/XOFF", "xonxoff"))
NEWLINES = (("只按 LF 分行", "lf"), ("CR、LF、CRLF 都分行", "any"))
ENCODINGS = ("utf-8", "gb18030", "gbk", "latin-1", "ascii")
STATES = {
    "closed": ("未打开", "neutral"),
    "open": ("已打开", "success"),
    "disconnected": ("等待重新打开", "warning"),
    "error": ("串口出错", "danger"),
}
ACTIVE = ("open", "disconnected")
# serial_set takes these while the port is open; the log file settings wait for the next opening.
LIVE = (
    "baudrate",
    "bytesize",
    "parity",
    "stopbits",
    "flow_control",
    "dtr",
    "rts",
    "encoding",
    "newline",
    "auto_reopen",
)


def port_text(entry: dict, probe_serial: str = "") -> str:
    """``COM25 · USB 串行设备 · 当前探针`` for the port list."""
    parts = [str(entry.get("port", ""))]
    if entry.get("description"):
        parts.append(str(entry["description"]))
    probe = entry.get("probe") or {}
    if probe and probe.get("probe_id") == probe_serial and probe_serial:
        parts.append("当前探针")
    elif probe:
        parts.append(f"探针 {probe.get('probe_id')}")
    return " · ".join(parts)


def port_tip(entry: dict) -> str:
    rows = [str(entry.get("port", ""))]
    for key, name in (
        ("description", "描述"),
        ("manufacturer", "制造商"),
        ("serial_number", "序列号"),
        ("location", "位置"),
    ):
        if entry.get(key):
            rows.append(f"{name}：{entry[key]}")
    if isinstance(entry.get("vid"), int) and isinstance(entry.get("pid"), int):
        rows.append(f"USB：{entry['vid']:04X}:{entry['pid']:04X}")
    probe = entry.get("probe") or {}
    if probe:
        rows.append(f"与探针 {probe.get('probe_id')} 是同一个 USB 设备")
    if entry.get("open"):
        rows.append("已由本程序打开")
    return "\n".join(rows)


class SerialPage(RttPage):
    TITLE = "串口终端"
    SUBTITLE = "查看设备串口输出并发送命令。端口由后台进程持有，烧录、复位和 RTT 采集时照常收发。"
    SETTINGS_TEXT = "串口设置"
    MODE = "serial"
    accepts_elf = False
    # The RTT page's shared texts in serial words; longer phrases first.
    PHRASES = (
        ("停止后、下次开始前仍可改为保存", "关闭后、下次打开前仍可改为保存"),
        ("打开即保存从采集开始的全部内容", "打开即保存从端口打开起的全部内容"),
        ("采集中或停止后仍可改为保存", "打开期间或关闭后仍可改为保存"),
        ("从采集开始到现在", "从端口打开到现在"),
        ("下次开始采集", "下次打开这个端口"),
        ("开始采集后", "打开端口后"),
        ("停止采集时", "关闭端口时"),
        ("采集仍在进行", "端口仍打开"),
        ("采集不受影响", "接收不受影响"),
        ("采集不中断", "接收不中断"),
        ("本次采集", "本次打开"),
        ("上次采集", "上次打开"),
        ("采集设置", "串口设置"),
        ("开始采集", "打开端口"),
    )

    open_requested = Signal()
    close_requested = Signal()
    refresh_requested = Signal()
    settings_changed = Signal(dict)  # Live settings of the open port, for serial_set.
    send_bytes_requested = Signal(object)  # Bytes for the open port.

    def __init__(self, parent=None):
        self.ports: list[dict] = []
        self.probe_serial = ""  # The current probe's serial number: its virtual serial port is the default.
        self._wanted_port = ""  # Remembered in the project; chosen when it is listed.
        self._after_cr = False
        self._worker_ready = False
        self._applying = False
        super().__init__(parent)

    def _say(self, text: str) -> str:
        for rtt, serial in self.PHRASES:
            text = text.replace(rtt, serial)
        return text

    # --- building ------------------------------------------------------------------------------

    def _build_header(self) -> None:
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
        set_prop(self.record_button, "iconOnly", False)
        self.record_button.hide()
        state.addWidget(self.record_button)
        self.target_button = button()  # The RTT page's "目标已暂停"; a serial port does not need the target.
        self.target_button.setParent(self)
        self.target_button.hide()
        self.state_detail = ElidedLabel("", "muted", Qt.TextElideMode.ElideRight)
        self.state_detail.setMinimumWidth(0)
        state.addWidget(self.state_detail, 1)
        self.header.insertLayout(3, state, 1)

        actions = self.header_actions
        self.counters = label("", "secondary")
        self.counters.setToolTip("接收：从端口读到的字节，包括界面来不及显示的部分\n发送：已写入端口的字节")
        actions.addWidget(self.counters)
        actions.addSpacing(4)
        self.keep_button = button("保存日志", variant="toggle")
        self.keep_button.setCheckable(True)
        self.keep_button.setChecked(True)
        self.keep_button.setAccessibleName("保存日志")
        icons.bind(self.keep_button, "save", "text_secondary", checked_role="accent")
        self.keep_button.clicked.connect(self._keep_clicked)
        self.port_combo = combo(elide=True)
        self.port_combo.setMinimumContentsLength(14)
        self.port_combo.setPlaceholderText("选择串口")
        self.port_combo.setAccessibleName("串口")
        self.port_combo.activated.connect(self._port_chosen)
        self.refresh_button = button(
            callback=self.refresh_requested.emit, variant="ghost", icon_name="refresh", tooltip="刷新端口列表"
        )
        self.baud = combo(editable=True)
        self.baud.addItems([str(rate) for rate in BAUD_RATES])
        self.baud.setCurrentText("115200")
        self.baud.setMinimumContentsLength(7)
        self.baud.lineEdit().setValidator(QIntValidator(50, 12_000_000, self.baud))
        self.baud.setToolTip("波特率；打开后修改立即生效")
        self.baud.setAccessibleName("波特率")
        self.baud.activated.connect(lambda _: self._live_changed())
        self.baud.lineEdit().editingFinished.connect(self._live_changed)
        self.open_button = button("打开", self._open_or_close, variant="primary", icon_name="play")
        self.settings_button = button(
            self.SETTINGS_TEXT, variant="toggle", tooltip="线路设置、文本编码和日志文件"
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
            self.port_combo,
            self.refresh_button,
            self.baud,
            self.open_button,
            self.settings_button,
            self.window_button,
        ):
            actions.addWidget(widget)
        self._sync_header()

    def _header_items(self) -> tuple[QWidget, ...]:
        return (self.record_button, self.keep_button, self.open_button)

    def _short_labels(self) -> tuple[tuple[QPushButton, str], ...]:
        return ((self.settings_button, self.SETTINGS_TEXT), (self.keep_button, "保存日志"))

    def _set_header_level(self, level: int) -> None:
        """0: everything; 1: no title; 2: no counters either; 3: short labels too."""
        super()._set_header_level(level)
        self.target_button.hide()

    def _build_terminal(self) -> QFrame:
        frame = super()._build_terminal()
        self.tabs.hide()  # A port has one stream: no channel tabs.
        self.terminal.channel = 0  # Sent lines get "› "; there is no channel column.
        self.terminal.setPlaceholderText(
            "还没有输出。选择端口后点击「打开」，设备经串口输出的内容显示在这里。"
        )
        return frame

    def _build_send(self) -> QFrame:
        bar = super()._build_send()
        self.down.hide()
        self.down.addItem("串口", 0)  # The send path asks for a channel; a port has one.
        self.ending.setCurrentIndex(1)  # CR LF: what most device shells expect.
        return bar

    def _combo(self, items) -> QComboBox:
        result = combo()
        for text, value in items:
            result.addItem(text, value)
        result.activated.connect(lambda _: self._live_changed())
        return result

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

        self.lock_note = label(
            "端口已打开：线路和文本设置修改后立即生效；日志文件设置下次打开时生效。", "hint", wrap=True
        )
        layout.addWidget(self.lock_note)
        layout.addWidget(label("端口", "section"))
        self.port_info = label("", "muted", wrap=True)
        self.port_info.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        layout.addWidget(self.port_info)
        layout.addWidget(divider())

        layout.addWidget(label("线路", "section"))
        grid = QGridLayout()
        grid.setHorizontalSpacing(8)
        grid.setVerticalSpacing(8)
        self.bytesize = self._combo([(str(size), size) for size in BYTESIZES])
        self.parity = self._combo(PARITIES)
        self.stopbits = self._combo(STOPBITS)
        self.flow = self._combo(FLOW_CONTROLS)
        for row, (name, widget) in enumerate(
            (("数据位", self.bytesize), ("校验", self.parity), ("停止位", self.stopbits), ("流控", self.flow))
        ):
            grid.addWidget(label(name, "field"), row, 0)
            grid.addWidget(widget, row, 1)
        grid.setColumnStretch(1, 1)
        layout.addLayout(grid)
        lines = QHBoxLayout()
        lines.setSpacing(12)
        self.dtr = QCheckBox("DTR")
        self.rts = QCheckBox("RTS")
        for box in (self.dtr, self.rts):
            box.setChecked(True)
            box.toggled.connect(lambda _: self._live_changed())
            lines.addWidget(box)
        lines.addStretch(1)
        layout.addLayout(lines)
        layout.addWidget(
            label(
                "打开后置位的输出线。部分 USB 串口固件要 DTR 才输出；有的板子把它们接到复位脚。",
                "muted",
                wrap=True,
            )
        )
        layout.addWidget(divider())

        layout.addWidget(label("文本", "section"))
        text_grid = QGridLayout()
        text_grid.setHorizontalSpacing(8)
        text_grid.setVerticalSpacing(8)
        self.encoding = combo(editable=True)
        self.encoding.addItems(list(ENCODINGS))
        self.encoding.setToolTip("设备输出文本的编码；无法解码的字节显示为 �，原始字节照常记录")
        self.encoding.activated.connect(lambda _: self._live_changed())
        self.encoding.lineEdit().editingFinished.connect(self._live_changed)
        self.newline = self._combo(NEWLINES)
        self.newline.setToolTip("按什么结束一行：只按 LF 时 CR 被去掉（与 RTT 相同）")
        text_grid.addWidget(label("编码", "field"), 0, 0)
        text_grid.addWidget(self.encoding, 0, 1)
        text_grid.addWidget(label("分行", "field"), 1, 0)
        text_grid.addWidget(self.newline, 1, 1)
        text_grid.setColumnStretch(1, 1)
        layout.addLayout(text_grid)
        self.reopen = QCheckBox("断开后自动重新打开")
        self.reopen.setChecked(True)
        self.reopen.setToolTip(
            "端口消失或出错后每秒检查；同名端口回来时（USB 端口还要序列号相同）用原设置重新打开"
        )
        self.reopen.toggled.connect(lambda _: self._live_changed())
        layout.addWidget(self.reopen)
        layout.addWidget(divider())

        layout.addWidget(label("日志文件", "section"))
        self.record_text = QCheckBox("文本日志（.log，可直接阅读）")
        self.record_text.setToolTip("与终端显示一致的文本：每行带日期和时间，也记下发送的内容和状态变化")
        self.record_raw = QCheckBox("原始数据（.jsonl）")
        self.record_raw.setToolTip("每行一个事件：原始字节、解码文本和状态变化，便于程序分析")
        for box in (self.record_text, self.record_raw):
            box.setChecked(True)
            box.toggled.connect(lambda _: self._sync_record())
            layout.addWidget(box)
        record_row = QHBoxLayout()
        record_row.setSpacing(6)
        self.record_dir = line_edit(native_path(str(default_serial_dir())))
        self.record_dir.setToolTip("日志目录。文件名带端口、打开时间和 ID，不会覆盖已有文件")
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
        for row, (name, edit, unit) in enumerate(
            (
                ("每卷大小", self.record_mb, "MiB"),
                ("保留卷数", self.record_files, "卷，0 为不限"),
                ("最低剩余空间", self.record_free, "MiB"),
            )
        ):
            limits.addWidget(label(name, "field"), row, 0)
            limits.addWidget(edit, row, 1)
            limits.addWidget(label(unit, "muted"), row, 2)
        limits.setColumnStretch(2, 1)
        layout.addLayout(limits)
        self.record_hint = label(
            "打开端口即写入，不受显示过滤和清空影响。标题行“保存日志”关闭时，日志在下次打开这个端口或退出程序时删除。"
            "两种格式都不选则不写文件。",
            "muted",
            wrap=True,
        )
        layout.addWidget(self.record_hint)
        self.record_status = label("", "hint", wrap=True)
        self.record_where = ElidedLabel("", "hint")
        self.record_where.setMinimumWidth(0)
        self.record_problem = label("", "danger", wrap=True)
        for widget in (self.record_status, self.record_where, self.record_problem):
            layout.addWidget(widget)
        layout.addStretch(1)
        area.setWidget(body)
        outer.addWidget(area)
        self.settings_area = area
        self._record_inputs = [
            self.record_text,
            self.record_raw,
            self.record_dir,
            self.record_browse,
            self.record_mb,
            self.record_files,
            self.record_free,
        ]
        self._settings_inputs = self._record_inputs  # Locked while the port is open; see _sync_inputs.
        return panel

    def _initial_state(self) -> None:
        self.snapshot = {"state": "closed", "enabled": False}
        self._announced = ("", "closed", "", 0, "")
        self.set_snapshot(self.snapshot)
        self.set_pending(0)

    # --- the port list --------------------------------------------------------------------------

    def set_ports(self, result: dict) -> None:
        """A ``serial_ports`` result: fill the list, keeping the choice."""
        driver = result.get("driver") or {}
        self.ports = [entry for entry in result.get("ports") or [] if isinstance(entry, dict)]
        current = self.port_combo.currentData() or self._wanted_port
        self.port_combo.blockSignals(True)
        self.port_combo.clear()
        for entry in self.ports:
            self.port_combo.addItem(port_text(entry, self.probe_serial), entry.get("port"))
            self.port_combo.setItemData(
                self.port_combo.count() - 1, port_tip(entry), Qt.ItemDataRole.ToolTipRole
            )
        index = self.port_combo.findData(current) if current else -1
        if index < 0 and not self._wanted_port:
            index = self._probe_port_index()
        self.port_combo.setCurrentIndex(index)
        self.port_combo.blockSignals(False)
        if driver.get("state") not in (None, "available"):
            self.port_combo.setPlaceholderText("串口不可用")
            self.show_banner("warning", "串口不可用", str(driver.get("message") or ""))
        else:
            self.port_combo.setPlaceholderText("没有串口" if not self.ports else "选择串口")
        self._show_port()
        self.set_actions()

    def _probe_port_index(self) -> int:
        """The current probe's virtual serial port (same USB serial number), or none: never another."""
        if not self.probe_serial:
            return -1
        for index, entry in enumerate(self.ports):
            probe = entry.get("probe") or {}
            if probe.get("probe_id") == self.probe_serial:
                return index
        return -1

    def set_probe(self, serial: str) -> None:
        """The probe of the connection bar; its serial port is marked and chosen when nothing else is."""
        if serial == self.probe_serial:
            return
        self.probe_serial = serial or ""
        if self.ports:
            self.set_ports({"ports": self.ports})

    def _port_chosen(self, _index: int) -> None:
        self._wanted_port = self.port_combo.currentData() or ""
        self._show_port()
        self.set_actions()
        self._show_state()

    def selected_port(self) -> str:
        return str(self.port_combo.currentData() or "")

    def _entry(self, name: str) -> dict:
        return next((entry for entry in self.ports if entry.get("port") == name), {})

    def _show_port(self) -> None:
        name = self.snapshot.get("port") if self.snapshot.get("enabled") else self.selected_port()
        entry = self._entry(name) if name else {}
        if self.snapshot.get("enabled"):
            entry = {**(self.snapshot.get("device") or {}), **entry, "port": name}
        text = port_tip(entry) if entry else "没有选择端口。点击标题行的刷新按钮重新列出端口。"
        self.port_info.setText(text)

    # --- settings ------------------------------------------------------------------------------

    def _live_values(self) -> dict:
        """The line and text settings as typed; raises ToolError for a value the worker would refuse."""
        baud = self.baud.currentText().strip()
        try:
            baudrate = int(baud)
        except ValueError as exc:
            raise ToolError("波特率请填写 50 到 12000000 之间的整数") from exc
        if not 50 <= baudrate <= 12_000_000:
            raise ToolError("波特率请填写 50 到 12000000 之间的整数")
        encoding = self.encoding.currentText().strip() or "utf-8"
        try:
            codecs.lookup(encoding)
        except LookupError as exc:
            raise ToolError(f"未知的文本编码：{encoding}") from exc
        return {
            "baudrate": baudrate,
            "bytesize": self.bytesize.currentData(),
            "parity": self.parity.currentData(),
            "stopbits": self.stopbits.currentData(),
            "flow_control": self.flow.currentData(),
            "dtr": self.dtr.isChecked(),
            "rts": self.rts.isChecked(),
            "encoding": encoding,
            "newline": self.newline.currentData(),
            "auto_reopen": self.reopen.isChecked(),
        }

    def open_params(self) -> dict:
        """Parameters for ``serial_open``; raises ToolError with a message for the operator."""
        port = self.selected_port()
        if not port:
            raise ToolError("请先选择串口；列表为空时点击刷新")
        params = {"port": port, **self._live_values()}
        if self._record_formats():
            folder = self.record_dir.text().strip()
            if not folder:
                raise ToolError("请选择日志目录；不想写日志文件时，取消勾选两种日志格式")
            params.update(
                record_dir=folder_from(folder, default_serial_dir()),  # A relative one: in the tool folder.
                record_keep=self._keep_wanted,
                record_text=self.record_text.isChecked(),
                record_raw=self.record_raw.isChecked(),
                record_max_bytes=bounded_text(self.record_mb.text(), "每卷大小", 1, 1024) * MIB,
                record_max_files=bounded_text(self.record_files.text(), "保留卷数", 0, 100),
                record_min_free_bytes=bounded_text(self.record_free.text(), "最低剩余空间", 0, MAX_FREE_MB)
                * MIB,
            )
        return params

    def _live_changed(self) -> None:
        """A line or text setting changed: an open port takes it at once (serial_set)."""
        if self._applying or not self.snapshot.get("enabled"):
            self._show_state()
            return
        try:
            values = self._live_values()
        except ToolError as exc:
            self.show_banner("error", "设置无效", str(exc))
            return
        config = self.snapshot.get("config") or {}
        changed = {key: value for key, value in values.items() if config.get(key) != value}
        if changed:
            self.settings_changed.emit(changed)

    def _show_config(self, config: dict) -> None:
        """Show the settings an open port uses (also after a change the worker refused)."""
        self._applying = True
        try:
            if config.get("baudrate"):
                self.baud.setCurrentText(str(config["baudrate"]))
            for widget, key in (
                (self.bytesize, "bytesize"),
                (self.parity, "parity"),
                (self.stopbits, "stopbits"),
                (self.flow, "flow_control"),
                (self.newline, "newline"),
            ):
                index = widget.findData(config.get(key))
                if index >= 0:
                    widget.setCurrentIndex(index)
            for box, key in ((self.dtr, "dtr"), (self.rts, "rts"), (self.reopen, "auto_reopen")):
                if isinstance(config.get(key), bool):
                    box.setChecked(config[key])
            if config.get("encoding"):
                self.encoding.setCurrentText(str(config["encoding"]))
        finally:
            self._applying = False

    def _choose_record_dir(self) -> None:
        path = QFileDialog.getExistingDirectory(self, "选择串口日志目录", self.record_dir.text())
        if path:
            self.record_dir.setText(native_path(path))

    def _sync_inputs(self) -> None:
        active = bool(self.snapshot.get("enabled"))
        for widget in self._record_inputs:
            widget.setEnabled(not active)
        self.port_combo.setEnabled(not active)
        self.refresh_button.setEnabled(self._worker_ready)
        self.lock_note.setVisible(active)
        self.rts.setEnabled(self.flow.currentData() != "rtscts")
        self.rts.setToolTip("RTS/CTS 流控时由硬件控制" if not self.rts.isEnabled() else "")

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

    def config_data(self) -> dict:
        """Settings as typed, for the project profile (section ``serial``)."""
        try:
            values = self._live_values()
        except ToolError:
            values = {}
        return {
            "port": self.selected_port() or self._wanted_port,
            "baudrate": self.baud.currentText().strip(),
            **{key: value for key, value in values.items() if key != "baudrate"},
            "record_text": self.record_text.isChecked(),
            "record_raw": self.record_raw.isChecked(),
            "record_keep": self._keep_wanted,
            # "" for the default folder, relative inside the tool folder: it follows when the tool moves.
            "record_dir": saved_dir(self.record_dir.text(), default_serial_dir()),
            "record_mb": self.record_mb.text().strip(),
            "record_files": self.record_files.text().strip(),
            "record_free_mb": self.record_free.text().strip(),
        }

    def apply_config(self, data) -> None:
        """Apply saved settings; values of the wrong type are skipped."""
        if not isinstance(data, dict):
            return
        if isinstance(data.get("port"), str):
            self._wanted_port = data["port"]
            index = self.port_combo.findData(data["port"]) if data["port"] else -1
            if index >= 0 and not self.snapshot.get("enabled"):
                self.port_combo.setCurrentIndex(index)
        if not self.snapshot.get("enabled"):
            # Combo values that are not offered and non-bool switches are skipped by _show_config.
            config = {key: data[key] for key in LIVE if key in data and key not in ("baudrate", "encoding")}
            baud = data.get("baudrate")
            if isinstance(baud, (str, int)) and not isinstance(baud, bool):
                config["baudrate"] = str(baud)
            if isinstance(data.get("encoding"), str):
                config["encoding"] = data["encoding"]
            self._show_config(config)
        if isinstance(data.get("record_dir"), str):
            self.record_dir.setText(native_path(folder_from(data["record_dir"], default_serial_dir())))
        for key, edit in (
            ("record_mb", self.record_mb),
            ("record_files", self.record_files),
            ("record_free_mb", self.record_free),
        ):
            if isinstance(data.get(key), str) and data[key]:
                edit.setText(data[key])
        for key, box in (("record_text", self.record_text), ("record_raw", self.record_raw)):
            if isinstance(data.get(key), bool):
                box.setChecked(data[key])
        if isinstance(data.get("record_keep"), bool) and not self.record_live():
            self._keep_wanted = data["record_keep"]
        self._sync_record()
        self._show_state()

    # --- state ---------------------------------------------------------------------------------

    def set_worker_ready(self, ready: bool) -> None:
        self._worker_ready = ready
        self._sync_inputs()
        self.set_actions()

    def set_snapshot(self, snapshot: dict) -> None:
        """A snapshot from a ``serial_state``/``serial_record`` event or a serial command's result."""
        self.flush()
        snapshot = dict(snapshot)
        snapshot["enabled"] = snapshot.get("state") in ACTIVE
        previous, self.snapshot = self.snapshot, snapshot
        stream = snapshot.get("stream_id") or ""
        if stream and stream != (previous.get("stream_id") or ""):
            self.transcript.reset_stream()
            self._after_cr = False
        if "rx_bytes" in snapshot:
            self.rx_bytes = int(snapshot.get("rx_bytes") or 0)
            self.tx_bytes = int(snapshot.get("tx_bytes") or 0)
        key = (
            stream,
            snapshot.get("state", "closed"),
            snapshot.get("reason", ""),
            snapshot.get("generation", 0),
            snapshot.get("error", ""),
        )
        if key != self._announced:
            self._announced = key
            self._announce(snapshot)
        if snapshot["enabled"] and isinstance(snapshot.get("config"), dict):
            self._show_config(snapshot["config"])
            if snapshot.get("reason") == "reopened":
                self.transcript.reset_stream()
        self._sync_inputs()
        self._sync_record()
        self._show_state()
        self._show_port()
        self._show_record()
        self._sync_send()
        self._update_counters()
        self.set_actions()

    def _announce(self, snapshot: dict) -> None:
        state, reason = snapshot.get("state", "closed"), snapshot.get("reason", "")
        if not reason:
            return  # A port never opened, or the page's own placeholder state.
        note = state_note({"event": "serial_state", **snapshot})
        if reason == "worker_exit":
            note = "工作进程已重启，端口已关闭"
        level = {
            "open": "info" if reason == "settings" else "success",
            "disconnected": "warning",
            "error": "error",
        }.get(state, "info")
        if note:
            self._queue_note(note, level)
        if state == "error":
            self._state_message("error", "串口出错", str(snapshot.get("error") or ""))
        elif state == "disconnected":
            self._clear_state_banner()
        elif state == "open":
            self._clear_state_banner()

    def _show_state(self) -> None:
        snapshot = self.snapshot
        state = snapshot.get("state", "closed")
        config = snapshot.get("config") or {}
        title, level = STATES.get(state, (state, "neutral"))
        port = str(snapshot.get("port") or "")
        if state == "open":
            title = f"{port} · {settings_text(config)}"
            device = snapshot.get("device") or {}
            parts = [str(device.get("description") or "")]
            if snapshot.get("generation", 0) > 1:
                parts.append(f"第 {snapshot['generation']} 次打开")
            detail = " · ".join(part for part in parts if part)
        elif state == "disconnected":
            title = f"{port} · 等待重新打开" if config.get("auto_reopen", True) else f"{port} · 已断开"
            detail = str(snapshot.get("error") or "")
        elif state == "error":
            detail = str(snapshot.get("error") or "")
        else:
            if snapshot.get("stream_id"):
                title = "已关闭"
            chosen = self.selected_port()
            try:
                planned = settings_text(self._live_values())
            except ToolError:
                planned = "设置有误"
            detail = f"下次打开：{chosen} · {planned}" if chosen else "选择端口后点击「打开」"
        self.state_dot.set_level(level)
        self.state_title.setText(title)
        self.state_detail.setText(detail)
        self.state_detail.setToolTip(detail)

    def _show_channels(self) -> None:
        pass  # A port has no channels.

    def set_target(self, connected: bool, state: str) -> None:
        pass  # Receiving does not depend on the target.

    def set_actions(self, **_ignored) -> None:
        active = bool(self.snapshot.get("enabled"))
        self.open_button.setText("关闭" if active else "打开")
        # The icon colour follows the variant: white on the primary fill, grey on a plain button.
        icons.rebind(
            self.open_button, "stop" if active else "play", "text_secondary" if active else "accent_text"
        )
        set_prop(self.open_button, "variant", "" if active else "primary")
        self.open_button.setEnabled(self._worker_ready and (active or bool(self.selected_port())))
        if not self._worker_ready:
            tip = "后台进程未就绪"
        elif active:
            tip = "关闭端口和日志文件；显示内容保留"
        elif self.selected_port():
            tip = f"打开 {self.selected_port()}，从这一刻开始接收（之前缓冲的数据丢弃）"
        else:
            tip = "先选择串口"
        self.open_button.setToolTip(tip)
        self._sync_header()

    def _open_or_close(self) -> None:
        if self.snapshot.get("enabled"):
            self.close_requested.emit()
        else:
            self.open_requested.emit()

    def worker_stopped(self) -> None:
        """The worker exited: its ports are closed; the page does not reopen them by itself."""
        self._worker_ready = False
        self._keep_pending = False
        snapshot = {**self.snapshot, "record_path": "", "recording": False}
        if not snapshot.get("record_keep", True):
            snapshot.update(record_files=[], record_error="", record_bytes=0)
        if snapshot.get("state") in ACTIVE:
            snapshot.update(state="closed", reason="worker_exit", error="")
        self.set_snapshot(snapshot)

    # --- data ----------------------------------------------------------------------------------

    def _lines_of(self, text: str) -> str:
        """``newline: any``: CR and CRLF end lines too, as in the log file (serialport/textlog.py)."""
        if (self.snapshot.get("config") or {}).get("newline") != "any" or not text:
            return text
        after_cr, self._after_cr = self._after_cr, text.endswith("\r")
        if after_cr and text.startswith("\n"):
            text = text[1:]  # The LF of a CRLF split between two reads.
        return text.replace("\r\n", "\n").replace("\r", "\n")

    def handle_event(self, event: dict) -> None:
        kind = event.get("event")
        if kind == "serial_data":
            if event.get("direction", "rx") != "rx" or event.get("stream_id") != self.snapshot.get(
                "stream_id"
            ):
                return
            try:
                data = base64.b64decode(event.get("data_b64") or "", validate=True)
            except (binascii.Error, ValueError):
                data = b""
            self.rx_bytes += len(data)
            shown = {**event, "channel": 0, "text": self._lines_of(str(event.get("text") or ""))}
            self._queue.append(("data", shown, data))
            self._schedule()
        elif kind == "serial_gap":
            dropped = int(event.get("dropped_bytes") or 0)
            self.rx_bytes += dropped
            self._queue_note(
                f"界面来不及显示，跳过 {event.get('dropped_events', 0)} 包（约 {human_size(dropped)}）；记录文件不受影响",
                "warning",
            )
        elif kind == "serial_warning":
            message = str(event.get("message") or "串口告警")
            self._queue_note(message, "warning")
            self.show_banner("warning", "串口告警", message)

    def sent(self, result: dict) -> None:
        """A ``serial_send`` result: count what was written and say what was not."""
        self.add_tx(int(result.get("written") or 0))
        if not result.get("complete", True):
            uncertain = int(result.get("uncertain_bytes") or 0)
            remaining = len(base64.b64decode(result.get("remaining_b64") or ""))
            note = f"只写出 {result.get('written', 0)} 字节，{remaining} 字节未确认发出（流控停住或写入超时）"
            if uncertain:
                note += f"；其中 {uncertain} 字节可能已部分发出，重发可能重复"
            self._queue_note(note, "warning")

    # --- sending -------------------------------------------------------------------------------

    def _sync_send(self) -> None:
        ready = self.snapshot.get("state") == "open"
        self.send_button.setEnabled(ready)
        self.send_button.setToolTip("写入端口（Enter）" if ready else "端口打开后才能发送")

    def _send(self) -> None:
        if not self.send_button.isEnabled():
            return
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
        except ToolError as exc:
            self.show_banner("error", "无法发送", str(exc))
            return
        self.input.remember(text)
        self.input.clear()
        self._queue.append(("sent", 0, echo, data, local_now()))
        self._schedule()
        self.send_bytes_requested.emit(data)

    def _record_folder(self) -> str:
        files = self.snapshot.get("record_files") or []
        folder = str(self.snapshot.get("record_path") or "") or (str(Path(files[-1]).parent) if files else "")
        return native_path(folder)
