from __future__ import annotations

from pathlib import Path

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QFileDialog,
    QFormLayout,
    QFrame,
    QGridLayout,
    QGroupBox,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QPlainTextEdit,
    QPushButton,
    QSizePolicy,
    QStackedWidget,
    QTableView,
    QTableWidget,
    QTableWidgetItem,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from daplink_tools.core.models import ConnectionConfig, ToolError, number

from .icons import icon
from .widgets import FileDropEdit, HexTableModel

FIRMWARE_SUFFIXES = (".hex", ".bin", ".elf", ".axf", ".out")
FIRMWARE_FILTER = "固件文件 (*.hex *.bin *.elf *.axf *.out);;所有文件 (*)"


def button(text: str, callback=None, primary=False) -> QPushButton:
    result = QPushButton(text)
    result.setMinimumHeight(34)
    if primary:
        result.setProperty("primary", True)
    if callback:
        result.clicked.connect(callback)
    return result


def description(text: str) -> QLabel:
    label = QLabel(text)
    label.setWordWrap(True)
    label.setProperty("muted", True)
    return label


def card(title: str = "") -> tuple[QFrame, QVBoxLayout]:
    frame = QFrame()
    frame.setObjectName("card")
    layout = QVBoxLayout(frame)
    layout.setContentsMargins(22, 20, 22, 20)
    layout.setSpacing(16)
    if title:
        label = QLabel(title)
        label.setProperty("role", "cardTitle")
        layout.addWidget(label)
    return frame, layout


class ConnectionPanel(QGroupBox):
    refresh_requested = Signal()
    connect_requested = Signal()
    disconnect_requested = Signal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("connectionCard")
        root = QVBoxLayout(self)
        root.setContentsMargins(18, 14, 18, 14)
        root.setSpacing(14)
        layout = QHBoxLayout()
        layout.setSpacing(12)
        root.addLayout(layout)
        self.probe = QComboBox()
        self.probe.currentTextChanged.connect(self.probe.setToolTip)
        self.probe.setMinimumContentsLength(18)
        self.probe.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self.probe.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.target = QComboBox()
        self.target.setEditable(True)
        self.target.addItems(["nrf54l", "cortex_m"])
        self.target.setMinimumWidth(130)
        self.target.setMaximumWidth(180)
        self.frequency = QComboBox()
        for text, value in [
            ("100 kHz", 100_000),
            ("500 kHz", 500_000),
            ("1 MHz", 1_000_000),
            ("2 MHz", 2_000_000),
            ("4 MHz", 4_000_000),
            ("8 MHz", 8_000_000),
            ("10 MHz", 10_000_000),
            ("16 MHz", 16_000_000),
            ("20 MHz", 20_000_000),
        ]:
            self.frequency.addItem(text, value)
        self.frequency.setCurrentIndex(2)
        self.frequency.setFixedWidth(110)
        self.mode = QComboBox()
        for text, value in [
            ("附加 · 保持运行", "attach"),
            ("连接并暂停", "halt"),
            ("复位期间连接", "under-reset"),
            ("先复位再连接", "pre-reset"),
        ]:
            self.mode.addItem(text, value)
        self.reset = QComboBox()
        for text, value in [
            ("目标默认", "default"),
            ("硬件复位", "hardware"),
            ("系统复位", "system"),
            ("内核复位", "core"),
        ]:
            self.reset.addItem(text, value)
        self.pack = QLineEdit()
        self.pack.setPlaceholderText("可选 CMSIS-Pack .pack 文件；内置目标无需填写")
        self.pack_browse = button("选择 Pack", self._choose_pack)
        self.refresh = button("", self.refresh_requested.emit)
        self.refresh.setIcon(icon("refresh"))
        self.refresh.setFixedWidth(36)
        self.refresh.setToolTip("刷新探针")
        self.refresh.setAccessibleName("刷新探针")
        self.connect_button = button("连接", self.connect_requested.emit, primary=True)
        self.connect_button.setIcon(icon("plug", "#ffffff"))
        self.disconnect_button = button("断开", self.disconnect_requested.emit)
        for title, control, stretch in [
            ("调试探针", self.probe, 1),
            ("目标芯片", self.target, 0),
            ("SWD 时钟", self.frequency, 0),
        ]:
            field = QVBoxLayout()
            field.setSpacing(6)
            label = QLabel(title)
            label.setProperty("role", "fieldLabel")
            field.addWidget(label)
            field.addWidget(control)
            layout.addLayout(field, stretch)
        for control in [self.refresh, self.connect_button, self.disconnect_button]:
            layout.addWidget(control, 0, Qt.AlignmentFlag.AlignBottom)
        self.advanced_toggle = button("", self._toggle_advanced)
        self.advanced_toggle.setCheckable(True)
        self.advanced_toggle.setIcon(icon("settings"))
        self.advanced_toggle.setFixedWidth(36)
        self.advanced_toggle.setToolTip("高级连接设置：连接模式、复位方式、CMSIS-Pack")
        self.advanced_toggle.setAccessibleName("高级连接设置")
        layout.addWidget(self.advanced_toggle, 0, Qt.AlignmentFlag.AlignBottom)
        self.advanced = QWidget()
        advanced_layout = QGridLayout(self.advanced)
        advanced_layout.setContentsMargins(0, 8, 0, 0)
        advanced_layout.setHorizontalSpacing(12)
        advanced_layout.addWidget(QLabel("连接模式"), 0, 0)
        advanced_layout.addWidget(self.mode, 0, 1)
        advanced_layout.addWidget(QLabel("复位方式"), 0, 2)
        advanced_layout.addWidget(self.reset, 0, 3)
        advanced_layout.addWidget(QLabel("目标支持包"), 1, 0)
        advanced_layout.addWidget(self.pack, 1, 1, 1, 2)
        advanced_layout.addWidget(self.pack_browse, 1, 3)
        advanced_layout.setColumnStretch(1, 1)
        advanced_layout.setColumnStretch(3, 1)
        root.addWidget(self.advanced)
        self.advanced.hide()
        self.inputs = [
            self.probe,
            self.target,
            self.frequency,
            self.mode,
            self.reset,
            self.pack,
            self.pack_browse,
        ]

    def _toggle_advanced(self):
        self.advanced.setVisible(self.advanced_toggle.isChecked())

    def _choose_pack(self):
        path, _ = QFileDialog.getOpenFileName(self, "选择 CMSIS-Pack", "", "CMSIS-Pack (*.pack)")
        if path:
            self.pack.setText(path)

    def config(self) -> ConnectionConfig:
        return ConnectionConfig.from_dict(
            {
                "probe_id": self.probe.currentData() or "",
                "target": self.target.currentText(),
                "frequency": self.frequency.currentData(),
                "connect_mode": self.mode.currentData(),
                "reset_type": self.reset.currentData(),
                "pack": self.pack.text().strip(),
            }
        )

    def set_discovery(self, probes: list[dict], targets: list[str]):
        selected = self.probe.currentData()
        self.probe.clear()
        for probe in probes:
            self.probe.addItem(f"{probe['description']}  [{probe['id']}]", probe["id"])
        if self.probe.findData(selected) >= 0:
            self.probe.setCurrentIndex(self.probe.findData(selected))
        current = self.target.currentText()
        self.target.clear()
        self.target.addItems(targets)
        self.target.setCurrentText(current)

    def raw_config(self) -> dict:
        return {
            "probe_id": self.probe.currentData() or "",
            "target": self.target.currentText(),
            "frequency": self.frequency.currentData(),
            "connect_mode": self.mode.currentData(),
            "reset_type": self.reset.currentData(),
            "pack": self.pack.text(),
        }

    def apply_config(self, data: dict):
        self.target.setCurrentText(str(data.get("target", "nrf54l")))
        for combo, key in [
            (self.frequency, "frequency"),
            (self.mode, "connect_mode"),
            (self.reset, "reset_type"),
        ]:
            index = combo.findData(data.get(key))
            if index >= 0:
                combo.setCurrentIndex(index)
        self.pack.setText(str(data.get("pack", "")))
        index = self.probe.findData(data.get("probe_id"))
        if index >= 0:
            self.probe.setCurrentIndex(index)


class ProgramPage(QWidget):
    requested = Signal(str, dict)

    def __init__(self, parent=None):
        super().__init__(parent)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(18)
        top = QHBoxLayout()
        top.setSpacing(18)
        file_card, file_layout = card()
        file_card.setObjectName("fileDropCard")
        hero = QHBoxLayout()
        hero.setSpacing(14)
        file_icon = QLabel()
        file_icon.setObjectName("fileIcon")
        file_icon.setPixmap(icon("file", "#5268dd").pixmap(28, 28))
        file_icon.setFixedSize(54, 54)
        file_icon.setAlignment(Qt.AlignmentFlag.AlignCenter)
        hero.addWidget(file_icon)
        file_heading = QVBoxLayout()
        file_heading.setSpacing(6)
        self.file_title = QLabel("选择或拖入固件")
        self.file_title.setProperty("role", "fileTitle")
        self.file_title.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.file_directory = description("HEX / BIN / ELF / AXF / OUT")
        self.file_directory.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        file_heading.addWidget(self.file_title)
        file_heading.addWidget(self.file_directory)
        hero.addLayout(file_heading, 1)
        self.browse = button("选择文件", self._choose_file)
        self.browse.setIcon(icon("folder"))
        hero.addWidget(self.browse)
        file_layout.addLayout(hero)
        file_row = QHBoxLayout()
        self.path = FileDropEdit(FIRMWARE_SUFFIXES)
        self.path.setPlaceholderText("也可以在这里输入固件路径")
        self.path.file_dropped.connect(self.set_path)
        file_row.addWidget(self.path, 1)
        file_layout.addLayout(file_row)
        self.base = QLineEdit("0x00000000")
        self.base.setToolTip("仅 BIN 使用，HEX / ELF 使用文件自身地址")
        self.bin_options = QWidget()
        bin_layout = QHBoxLayout(self.bin_options)
        bin_layout.setContentsMargins(0, 0, 0, 0)
        bin_layout.addWidget(QLabel("BIN 写入地址"))
        bin_layout.addWidget(self.base)
        file_layout.addWidget(self.bin_options)
        self.bin_options.hide()
        top.addWidget(file_card, 1)
        options, option_layout = card("烧录选项")
        options.setFixedWidth(245)
        self.preserve = QCheckBox("保留未覆盖数据")
        self.preserve.setToolTip("先读出涉及擦除块中未被镜像覆盖的数据，擦写后恢复")
        self.preserve.setChecked(True)
        self.run_after = QCheckBox("完成后复位运行")
        self.run_after.setChecked(True)
        self.reset_before = QCheckBox("烧录前复位")
        self.reset_before.setChecked(True)
        for check in [self.reset_before, self.run_after, self.preserve]:
            option_layout.addWidget(check)
        top.addWidget(options)
        layout.addLayout(top)

        preview_card, preview_layout = card()
        preview_header = QHBoxLayout()
        preview_title = QLabel("镜像信息")
        preview_title.setProperty("role", "cardTitle")
        preview_header.addWidget(preview_title)
        preview_header.addStretch()
        self.image_state = description("未解析")
        self.image_state.setWordWrap(False)
        preview_header.addWidget(self.image_state)
        preview_layout.addLayout(preview_header)
        self.preview_stack = QStackedWidget()
        empty = QWidget()
        empty_layout = QVBoxLayout(empty)
        empty_layout.setSpacing(10)
        empty_layout.addStretch()
        empty_icon = QLabel()
        empty_icon.setPixmap(icon("memory", "#a1aec5").pixmap(38, 38))
        empty_icon.setAlignment(Qt.AlignmentFlag.AlignCenter)
        empty_layout.addWidget(empty_icon)
        hint = QLabel("查看固件的加载地址与文件信息")
        hint.setAlignment(Qt.AlignmentFlag.AlignCenter)
        hint.setProperty("role", "emptyTitle")
        empty_layout.addWidget(hint)
        note = description("点击「预览镜像」查看详情，也可以直接开始烧录")
        note.setAlignment(Qt.AlignmentFlag.AlignCenter)
        empty_layout.addWidget(note)
        empty_layout.addStretch()
        self.preview_stack.addWidget(empty)
        self.summary = QPlainTextEdit()
        self.summary.setObjectName("imageSummary")
        self.summary.setReadOnly(True)
        self.summary.setLineWrapMode(QPlainTextEdit.LineWrapMode.NoWrap)
        self.preview_stack.addWidget(self.summary)
        preview_layout.addWidget(self.preview_stack, 1)
        layout.addWidget(preview_card, 1)

        action_card, row_layout = card()
        self.action_bar = action_card
        row_layout.setContentsMargins(20, 14, 20, 14)
        row = QHBoxLayout()
        row.setSpacing(10)
        self.inspect = button("预览镜像", lambda: self._request("inspect"))
        self.inspect.setIcon(icon("eye"))
        self.inspect.setToolTip("仅解析文件并显示地址和 SHA256，不写入目标")
        self.program = button("烧录并校验", lambda: self._request("prepare"), primary=True)
        self.program.setIcon(icon("download", "#ffffff"))
        self.program.setMinimumHeight(42)
        self.program.setMinimumWidth(170)
        self.program.setToolTip("检查文件与目标地址后立即烧录，无需再次确认")
        self.verify = button("仅校验", lambda: self._request("verify"))
        self.verify.setIcon(icon("check"))
        for item in [self.inspect, self.verify]:
            row.addWidget(item)
        row.addStretch()
        row.addWidget(self.program)
        row_layout.addLayout(row)
        layout.addWidget(action_card)
        self.path.textChanged.connect(self._update_file)
        self.base.textChanged.connect(self._invalidate_preview)

    def _choose_file(self):
        path, _ = QFileDialog.getOpenFileName(self, "选择固件", self.path.text(), FIRMWARE_FILTER)
        if path:
            self.set_path(path)

    def set_path(self, path: str):
        self.path.setText(path)
        self._update_file()

    def _update_file(self):
        path = self.path.text().strip()
        self.file_title.setText(Path(path).name if path else "选择或拖入固件")
        self.file_title.setToolTip(path)
        self.file_directory.setText(str(Path(path).parent) if path else "HEX / BIN / ELF / AXF / OUT")
        self.file_directory.setToolTip(path)
        self.bin_options.setVisible(path.lower().endswith(".bin"))

        self._invalidate_preview()

    def _invalidate_preview(self):
        self.summary.clear()
        self.image_state.setText("未解析")
        self.preview_stack.setCurrentIndex(0)

    def params(self) -> dict:
        path = self.path.text().strip()
        if not path:
            raise ToolError("请先选择固件文件")
        return {
            "kind": "program",
            "path": path,
            "base_address": number(self.base.text(), "BIN 基地址") if path.lower().endswith(".bin") else None,
            "preserve": self.preserve.isChecked(),
            "run_after": self.run_after.isChecked(),
            "reset_before": self.reset_before.isChecked(),
        }

    def _request(self, command: str):
        # Parsing and error handling are centralized in MainWindow.request.
        self.requested.emit(command, {"source": "program"})

    def show_summary(self, data: dict):
        lines = [
            f"文件：{data['name']}    ·    {data['size']:,} 字节",
            f"SHA256：{data['sha256']}",
            "加载地址：",
        ]
        lines.extend(
            f"  0x{s['address']:08X} — 0x{s['address'] + s['length'] - 1:08X}   {s['length']:,} 字节"
            for s in data["segments"]
        )
        self.summary.setPlainText("\n".join(lines))
        self.image_state.setText(f"{len(data['segments'])} 个地址段 · {data['size']:,} 字节")
        self.preview_stack.setCurrentIndex(1)


class MemoryPage(QWidget):
    requested = Signal(str, dict)
    export_requested = Signal()

    def __init__(self, parent=None):
        super().__init__(parent)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        self.tabs = QTabWidget()
        read_tab, write_tab = QWidget(), QWidget()
        read_layout, write_layout = QVBoxLayout(read_tab), QVBoxLayout(write_tab)
        for inner in [read_layout, write_layout]:
            inner.setContentsMargins(0, 12, 0, 0)
            inner.setSpacing(16)
        self.tabs.addTab(read_tab, "读取与导出")
        self.tabs.addTab(write_tab, "按地址写入")
        layout.addWidget(self.tabs, 1)
        read_box = QGroupBox("按地址读取")
        read_row = QHBoxLayout(read_box)
        self.address = QLineEdit("0x00000000")
        self.length = QLineEdit("0x100")
        self.read = button("读取", lambda: self.requested.emit("read", {}), primary=True)
        self.read.setIcon(icon("memory", "#ffffff"))
        self.export = button("导出 BIN", self.export_requested.emit)
        self.export.setIcon(icon("save"))
        self.export.setEnabled(False)
        read_row.addWidget(QLabel("起始地址"))
        read_row.addWidget(self.address)
        read_row.addWidget(QLabel("长度 / 字节"))
        read_row.addWidget(self.length)
        read_row.addWidget(self.read)
        read_row.addWidget(self.export)
        read_layout.addWidget(read_box)
        write_box = QGroupBox("按地址写入")
        form = QFormLayout(write_box)
        self.write_address = QLineEdit("0x00000000")
        form.addRow("写入地址", self.write_address)
        self.write_source = QComboBox()
        self.write_source.addItems(["十六进制字节", "BIN 文件"])
        form.addRow("数据来源", self.write_source)
        self.data = QPlainTextEdit()
        self.data.setPlaceholderText("例如：01 02 A0 FF，不含 0x 前缀；按字节顺序写入")
        self.data.setMaximumHeight(66)
        form.addRow("字节数据", self.data)
        self.file = FileDropEdit((".bin",))
        self.file.setPlaceholderText("拖入 BIN 文件，或点击选择")
        self.file.file_dropped.connect(lambda _: self.write_source.setCurrentIndex(1))
        bin_row = QHBoxLayout()
        bin_row.addWidget(self.file)
        self.browse = button("选择 BIN", self._choose_bin)
        bin_row.addWidget(self.browse)
        form.addRow("BIN 文件", bin_row)
        self.write_source.currentIndexChanged.connect(
            lambda index: (form.setRowVisible(self.data, index == 0), form.setRowVisible(bin_row, index == 1))
        )
        form.setRowVisible(bin_row, False)
        self.preserve = QCheckBox("保留擦除块内未覆盖数据")
        self.preserve.setChecked(True)
        form.addRow(self.preserve)
        self.write = button("预览写入并校验", lambda: self.requested.emit("prepare", {"source": "memory"}))
        form.addRow(self.write)
        write_layout.addWidget(write_box)
        write_layout.addWidget(
            description(
                "写入前会暂停目标。Flash 使用擦写算法，RAM 直接写入；"
                "完成后逐字节校验并保持暂停，可在设备与控制页继续运行。"
            )
        )
        write_layout.addStretch()
        self.read_summary = description("输入起始地址和读取长度。支持十进制或 0x 十六进制，单次最多 16 MiB。")
        read_layout.addWidget(self.read_summary)
        self.model = HexTableModel(self)
        self.table = QTableView()
        self.table.setModel(self.model)
        self.table.setAlternatingRowColors(True)
        self.table.verticalHeader().hide()
        self.table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Fixed)
        self.table.setColumnWidth(0, 100)
        for column in range(1, 17):
            self.table.setColumnWidth(column, 34)
        self.table.horizontalHeader().setSectionResizeMode(17, QHeaderView.ResizeMode.Stretch)
        read_layout.addWidget(self.table, 1)

    def _choose_bin(self):
        path, _ = QFileDialog.getOpenFileName(self, "选择原始 BIN 数据", "", "BIN 文件 (*.bin)")
        if path:
            self.file.setText(path)
            self.write_source.setCurrentIndex(1)

    def write_params(self) -> dict:
        params = {
            "kind": "write",
            "address": number(self.write_address.text(), "写入地址"),
            "preserve": self.preserve.isChecked(),
        }
        if self.write_source.currentIndex() == 1:
            if not self.file.text().strip():
                raise ToolError("请先选择 BIN 文件")
            params["path"] = self.file.text().strip()
        else:
            params["data"] = self.data.toPlainText()
        return params


class ErasePage(QWidget):
    requested = Signal(str, dict)

    def __init__(self, parent=None):
        super().__init__(parent)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(18)
        box, range_layout = card("范围擦除")
        range_layout.addWidget(description("只擦除指定地址范围。执行前会列出按完整擦除块对齐后的实际边界。"))
        form = QFormLayout()
        form.setSpacing(16)
        range_layout.addLayout(form)
        self.address = QLineEdit("0x00000000")
        self.length = QLineEdit("0x1000")
        form.addRow("起始地址", self.address)
        form.addRow("长度 / 字节", self.length)
        self.erase_range = button(
            "预览范围擦除", lambda: self.requested.emit("prepare", {"source": "erase_range"})
        )
        form.addRow(self.erase_range)
        layout.addWidget(box)
        full, full_layout = card("全片擦除")
        full_layout.addWidget(
            description(
                "删除目标的可擦除 Flash 数据，并读回查空。配置区影响取决于芯片算法；此操作不执行 Recover 解锁。"
            )
        )
        self.erase_all = button("预览全片擦除", lambda: self.requested.emit("prepare", {"kind": "erase_all"}))
        self.erase_all.setProperty("danger", True)
        full_row = QHBoxLayout()
        full_row.addWidget(self.erase_all)
        full_row.addStretch()
        full_layout.addLayout(full_row)
        layout.addWidget(full)
        layout.addWidget(description("擦除后目标保持暂停。所有擦除操作均需核对范围后确认。"))
        layout.addStretch()


class DevicePage(QWidget):
    requested = Signal(str, dict)

    def __init__(self, parent=None):
        super().__init__(parent)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(18)
        self.detail = QLabel("连接后显示目标信息和内存布局。")
        self.detail.setWordWrap(True)
        layout.addWidget(self.detail)
        row = QHBoxLayout()
        self.controls = []
        for text, action in [
            ("复位运行", "reset"),
            ("复位并暂停", "reset_halt"),
            ("暂停", "halt"),
            ("继续运行", "resume"),
        ]:
            control = button(
                text, lambda checked=False, a=action: self.requested.emit("control", {"action": a})
            )
            self.controls.append(control)
            control.setIcon(
                icon("refresh" if action.startswith("reset") else "play" if action == "resume" else "device")
            )
            row.addWidget(control)
        self.refresh = button("刷新状态", lambda: self.requested.emit("info", {}))
        row.addWidget(self.refresh)
        layout.addLayout(row)
        layout.addWidget(
            description(
                "复位方式在高级连接设置中选择；硬件复位需要正确连接 NRST。"
                "烧录、写入和擦除会暂停目标；普通读取保持当前运行状态。"
            )
        )
        self.regions = QTableWidget(0, 6)
        self.regions.setHorizontalHeaderLabels(["区域", "类型", "起始地址", "结束地址", "大小", "擦除块"])
        self.regions.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self.regions.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        self.regions.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
        self.regions.verticalHeader().hide()
        layout.addWidget(self.regions, 1)

    def show_info(self, data: dict):
        self.detail.setText(
            f"{data['target']}  ·  {data['backend']}\n探针：{data['probe_id']}  ·  状态：{data['state']}"
        )
        self.regions.setRowCount(len(data["regions"]))
        for row, region in enumerate(data["regions"]):
            values = [
                region["name"],
                region["kind"],
                f"0x{region['start']:08X}",
                f"0x{region['start'] + region['length'] - 1:08X}",
                f"{region['length']:,}",
                f"{region['blocksize']:,}" if region["erasable"] else "不可擦除",
            ]
            for column, value in enumerate(values):
                self.regions.setItem(row, column, QTableWidgetItem(value))
