from __future__ import annotations

from pathlib import Path

from PySide6.QtCore import Signal
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QFileDialog,
    QFormLayout,
    QGridLayout,
    QGroupBox,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QPlainTextEdit,
    QPushButton,
    QTableView,
    QTableWidget,
    QTableWidgetItem,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from daplink_tools.core.models import ConnectionConfig, ToolError, number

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


class ConnectionPanel(QGroupBox):
    refresh_requested = Signal()
    connect_requested = Signal()
    disconnect_requested = Signal()

    def __init__(self, parent=None):
        super().__init__("连接配置", parent)
        layout = QGridLayout(self)
        self.probe = QComboBox()
        self.probe.setMinimumContentsLength(26)
        self.target = QComboBox()
        self.target.setEditable(True)
        self.target.addItems(["nrf54l", "cortex_m"])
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
        self.refresh = button("刷新探针", self.refresh_requested.emit)
        self.connect_button = button("连接", self.connect_requested.emit, primary=True)
        self.disconnect_button = button("断开", self.disconnect_requested.emit)
        layout.addWidget(QLabel("CMSIS-DAP"), 0, 0)
        layout.addWidget(self.probe, 0, 1, 1, 5)
        layout.addWidget(self.refresh, 0, 6)
        layout.addWidget(self.connect_button, 0, 7)
        layout.addWidget(self.disconnect_button, 0, 8)
        for column, title, control in [
            (0, "目标芯片", self.target),
            (2, "SWD 时钟", self.frequency),
            (4, "连接模式", self.mode),
            (6, "复位方式", self.reset),
        ]:
            layout.addWidget(QLabel(title), 1, column)
            layout.addWidget(control, 1, column + 1, 1, 2 if column == 6 else 1)
        layout.addWidget(QLabel("目标支持包"), 2, 0)
        layout.addWidget(self.pack, 2, 1, 1, 6)
        layout.addWidget(self.pack_browse, 2, 7, 1, 2)
        self.inputs = [
            self.probe,
            self.target,
            self.frequency,
            self.mode,
            self.reset,
            self.pack,
            self.pack_browse,
        ]
        for column in (1, 3, 5):
            layout.setColumnStretch(column, 1)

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
        layout.addWidget(description("支持 HEX、BIN、ELF。可拖入固件，独立预览镜像，或直接烧录并校验。"))
        box = QGroupBox("固件镜像")
        form = QFormLayout(box)
        file_row = QHBoxLayout()
        self.path = FileDropEdit(FIRMWARE_SUFFIXES)
        self.path.setPlaceholderText("拖入固件，或点击选择文件")
        self.path.file_dropped.connect(self.set_path)
        self.browse = button("选择文件", self._choose_file)
        file_row.addWidget(self.path, 1)
        file_row.addWidget(self.browse)
        form.addRow("固件文件", file_row)
        self.base = QLineEdit("0x00000000")
        self.base.setToolTip("仅 BIN 使用，HEX / ELF 使用文件自身地址")
        form.addRow("BIN 基地址", self.base)
        self.preserve = QCheckBox("保留涉及擦除块中未覆盖的数据（先读后恢复）")
        self.preserve.setChecked(True)
        self.run_after = QCheckBox("烧录与校验通过后复位运行")
        self.run_after.setChecked(True)
        self.reset_before = QCheckBox("烧录前复位并暂停目标")
        self.reset_before.setChecked(True)
        form.addRow(self.preserve)
        form.addRow(self.reset_before)
        form.addRow(self.run_after)
        layout.addWidget(box)
        row = QHBoxLayout()
        self.inspect = button("预览镜像", lambda: self._request("inspect"))
        self.inspect.setToolTip("仅解析文件并显示地址和 SHA256，不写入目标")
        self.program = button("烧录并校验", lambda: self._request("prepare"), primary=True)
        self.program.setToolTip("检查文件与目标地址后立即烧录，无需再次确认")
        self.verify = button("仅校验", lambda: self._request("verify"))
        for item in [self.inspect, self.program, self.verify]:
            row.addWidget(item)
        row.addStretch()
        layout.addLayout(row)
        self.summary = QPlainTextEdit()
        self.summary.setReadOnly(True)
        self.summary.setPlaceholderText("镜像解析结果：文件大小、SHA256 和加载地址段")
        layout.addWidget(self.summary, 1)

    def _choose_file(self):
        path, _ = QFileDialog.getOpenFileName(self, "选择固件", self.path.text(), FIRMWARE_FILTER)
        if path:
            self.set_path(path)

    def set_path(self, path: str):
        self.path.setText(path)
        self.summary.setPlainText(
            f"已选择：{Path(path).name}\n可点击“预览镜像”查看详情，或直接“烧录并校验”。"
        )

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
            f"文件：{data['name']}",
            f"数据量：{data['size']:,} 字节",
            f"SHA256：{data['sha256']}",
            "",
            "加载地址：",
        ]
        lines.extend(
            f"  0x{s['address']:08X} — 0x{s['address'] + s['length'] - 1:08X}   {s['length']:,} 字节"
            for s in data["segments"]
        )
        self.summary.setPlainText("\n".join(lines))


class MemoryPage(QWidget):
    requested = Signal(str, dict)
    export_requested = Signal()

    def __init__(self, parent=None):
        super().__init__(parent)
        layout = QVBoxLayout(self)
        layout.addWidget(
            description("地址和长度支持十进制或 0x 十六进制。读写限定在目标内存图的 Flash / RAM 内。")
        )
        self.tabs = QTabWidget()
        read_tab, write_tab = QWidget(), QWidget()
        read_layout, write_layout = QVBoxLayout(read_tab), QVBoxLayout(write_tab)
        self.tabs.addTab(read_tab, "读取与导出")
        self.tabs.addTab(write_tab, "按地址写入")
        layout.addWidget(self.tabs, 1)
        read_box = QGroupBox("按地址读取")
        read_row = QHBoxLayout(read_box)
        self.address = QLineEdit("0x00000000")
        self.length = QLineEdit("0x100")
        self.read = button("读取", lambda: self.requested.emit("read", {}), primary=True)
        self.export = button("导出 BIN", self.export_requested.emit)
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
        self.preserve = QCheckBox("Flash 写入时保留擦除块内未覆盖数据；RAM 直接写入")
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
        self.read_summary = description(
            "尚未读取。完整数据最多 16 MiB，表格预览前 64 KiB；导出包含完整读取结果。"
        )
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
        layout.addWidget(
            description("擦除前会展示实际擦除范围。地址未对齐时按完整擦除块扩展，只有确认预览后才执行。")
        )
        box = QGroupBox("按地址范围擦除")
        form = QFormLayout(box)
        self.address = QLineEdit("0x00000000")
        self.length = QLineEdit("0x1000")
        form.addRow("起始地址", self.address)
        form.addRow("长度 / 字节", self.length)
        self.erase_range = button(
            "预览范围擦除", lambda: self.requested.emit("prepare", {"source": "erase_range"})
        )
        form.addRow(self.erase_range)
        layout.addWidget(box)
        full = QGroupBox("全片擦除")
        full_layout = QVBoxLayout(full)
        full_layout.addWidget(
            description(
                "使用目标 Flash 算法执行全擦，并对列出的可擦除 Flash 区域查空。"
                "实际配置区影响由目标算法决定；这与 Recover 解锁不同。"
            )
        )
        self.erase_all = button("预览全片擦除", lambda: self.requested.emit("prepare", {"kind": "erase_all"}))
        self.erase_all.setProperty("danger", True)
        full_layout.addWidget(self.erase_all)
        layout.addWidget(full)
        layout.addWidget(
            description(
                "普通连接始终禁止自动解锁擦除。受保护目标将报告连接失败，"
                "本版不提供绕过保护的隐式 Recover。擦除后目标保持暂停。"
            )
        )
        layout.addStretch()


class DevicePage(QWidget):
    requested = Signal(str, dict)

    def __init__(self, parent=None):
        super().__init__(parent)
        layout = QVBoxLayout(self)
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
            row.addWidget(control)
        self.refresh = button("刷新状态", lambda: self.requested.emit("info", {}))
        row.addWidget(self.refresh)
        layout.addLayout(row)
        layout.addWidget(
            description(
                "复位方式使用顶部连接配置；硬件复位需要探针 NRST 与目标正确连接。"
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
