"""Diagnostics page: fault snapshots and their analysis, and peripheral registers by SVD.

Like the other pages it never talks to the worker. MainWindow runs ``core_snapshot`` and ``read_mmio``,
connecting first without reset or halt so that a fault on the target survives. Everything else stays in this
process (docs/fault-api.md#界面): the ELF is indexed, snapshots are analysed (core/fault.py), saved and opened,
and SVD files are parsed and expanded (core/svd.py), all on background threads. Snapshot files and SVDs open
without a connection, so a fault can be looked at again later, without the hardware.
"""

from __future__ import annotations

from datetime import datetime
from pathlib import Path

from PySide6.QtCore import QPoint, Qt, QUrl, Signal
from PySide6.QtGui import QColor, QDesktopServices, QGuiApplication
from PySide6.QtWidgets import (
    QAbstractItemView,
    QAbstractScrollArea,
    QCheckBox,
    QFileDialog,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QMenu,
    QMessageBox,
    QScrollArea,
    QStackedWidget,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)

from daplink_tools.core.elf import load_elf
from daplink_tools.core.fault import (
    BASELINE,
    KIND_TEXT,
    UNREADABLE_TEXT,
    analyse,
    basis_text,
    bit_text,
    exception_text,
    hex32,
    load_snapshot,
    place_text,
    report_text,
    save_snapshot,
    snapshot_name,
    stop_text,
    unique_path,
)
from daplink_tools.core.models import ToolError
from daplink_tools.core.svd import enum_name, field_value, load_builtin, load_svd
from daplink_tools.core.unwind import is_exc_return
from daplink_tools.paths import default_snapshot_dir, folder_from, saved_dir

from . import icons, theme
from .pages import Page, state_label
from .tasks import Tasks
from .widgets import (
    Dot,
    ElidedLabel,
    FileDropEdit,
    Pill,
    Segmented,
    button,
    card,
    combo,
    divider,
    label,
    line_edit,
    mono_font,
    native_path,
    set_prop,
    vline,
)

ELF_SUFFIXES = (".elf", ".axf", ".out")
SVD_SUFFIXES = (".svd", ".xml")
SNAPSHOT_SUFFIXES = (".json",)
FAULT, PERIPHERALS = 0, 1
PARTS = ("fault", "peripherals")
PANEL_WIDTH = 300
LIST_WIDTH = 270
NARROW_WIDTH = 1060  # A narrower page hides the settings panel, as the variable page does.
STACK_CHOICES = ((256, "256 B"), (1024, "1 KiB"), (4096, "4 KiB"), (16384, "16 KiB"))
DEFAULT_STACK = 1024
CODE_BYTES = 32
MMIO_WIDTHS = (8, 16, 32)
MAX_MMIO = 1024  # Registers in one read_mmio; MainWindow splits larger reads.
KIND_STATE = {
    "fault": ("发现故障", "danger"),
    "lockup": ("CPU 锁死", "danger"),
    "unknown": ("无法判断", "warning"),
    "none": ("没有故障", "success"),
}
KIND_PILL = {"fault": "danger", "lockup": "danger", "unknown": "warning", "none": "success"}
ACCESS_TEXT = {
    "read-only": "只读",
    "write-only": "只写",
    "read-write": "读写",
    "writeOnce": "写一次",
    "read-writeOnce": "读写一次",
}
MMIO_ERRORS = {"bus_fault": "总线错误", "secure": "无安全权限", "error": "读取出错"}
FRAME_REGISTERS = ("r0", "r1", "r2", "r3", "r12", "lr", "pc", "xpsr")
REGISTER, ADDRESS, VALUE, RESET, ACCESS = range(5)


def snapshot_default() -> str:
    return str(default_snapshot_dir())


def snapshot_time(snapshot: dict) -> datetime:
    """When the snapshot was taken; now when the file does not say."""
    try:
        return datetime.fromisoformat(str(snapshot.get("time") or ""))
    except ValueError:
        return datetime.now()


def time_text(snapshot: dict) -> str:
    try:
        return datetime.fromisoformat(str(snapshot.get("time") or "")).strftime("%Y-%m-%d %H:%M:%S")
    except ValueError:
        return "时间未知"


def sized_hex(value: int, bits: int) -> str:
    return f"0x{value & ((1 << bits) - 1):0{max(2, (bits + 3) // 4)}X}"


def bits_text(field: dict) -> str:
    low = field["lsb"]
    high = low + field["width"] - 1
    return f"[{high}:{low}]" if high != low else f"[{low}]"


def field_text(field: dict, value: int) -> str:
    """A field of ``value``: the number and, when the SVD names it, the enumerated name."""
    part = field_value(value, field)
    shown = str(part) if part < 10 else f"0x{part:X}"
    name = enum_name(field, part)
    return f"{shown} · {name}" if name else shown


def short_path(register: dict, peripheral: str) -> str:
    path = register["path"]
    return path[len(peripheral) + 1 :] if path.startswith(peripheral + ".") else path


def readable_now(register: dict) -> bool:
    """Read by “读取”: readable, without a read side effect, with a width the bus access can have."""
    size = register["size"]
    return (
        register["readable"]
        and not register["read_action"]
        and size in MMIO_WIDTHS
        and register["address"] % (size // 8) == 0
    )


# --- work off the UI thread (ui/tasks.py) -----------------------------------------------------------------


def analyse_snapshot(snapshot: dict, elf) -> tuple[dict, dict]:
    """The report, and the functions the exception frame's PC and LR are in (for the frame card)."""
    report = analyse(snapshot, elf)
    names = {}
    frame = report.get("frame")
    if frame and elf is not None:
        for key in ("pc", "lr"):
            value = frame["registers"].get(key)
            if not isinstance(value, int) or is_exc_return(value):
                continue
            address = value & ~1
            found = elf.function_at(address)
            if found:
                names[key] = found[0] + (f"+0x{address - found[1]:X}" if address != found[1] else "")
    return report, names


def save_into(folder: str, snapshot: dict, elf) -> Path:
    return save_snapshot(unique_path(folder, snapshot_name(snapshot_time(snapshot))), snapshot, elf)


def write_text(path: str, text: str) -> str:
    Path(path).write_text(text, encoding="utf-8")
    return path


def open_svd(source: dict):
    """The device, its peripheral list, and whether the file marks any read side effect."""
    device = load_builtin(source["name"]) if source["source"] == "pyocd" else load_svd(source["path"])
    return device, device.peripherals(), device.root.find(".//readAction") is not None


class DiagnosticsPage(Page):
    snapshot_requested = Signal()
    read_requested = Signal(list)  # [{"address", "width"}], for read_mmio
    logged = Signal(str, str)  # level, message for the operation log

    def __init__(self, parent=None):
        super().__init__(
            "诊断",
            "读取故障快照，分析故障原因、出错位置和调用链；按 SVD 查看外设寄存器。",
            parent,
            max_width=1680,
        )
        self.setAcceptDrops(True)
        self.loader = Tasks(self)  # ELF, analysis and snapshot files, one at a time.
        self.svd_tasks = Tasks(self)  # SVD files and the expansion of peripherals.
        # Faults
        self.elf = None
        self._elf_token = 0
        self._elf_wanted = ""
        self._elf_note = ""  # loading or failed; empty when settled.
        self._elf_problem = ""
        self.snapshot: dict | None = None
        self.report: dict | None = None
        self._names: dict = {}
        self._snapshot_path = ""  # The file the snapshot was opened from or saved to.
        self._analysis_token = 0
        self._analysing = False
        self._announced = False
        self._shared = {"watch": "", "rtt": "", "program": ""}
        self._snapshot_dir = snapshot_default()
        self._panel_wanted = True
        self._narrow = False
        self._allowed = {"snapshot": False, "read": False}
        self._supported = {"snapshot": True, "read": True}
        # Peripherals
        self.svd = None
        self._svd_source: dict | None = None
        self._svd_file = ""
        self._builtin = ""  # The SVD the target brings (info.svd), kept after disconnecting.
        self._svd_token = 0
        self._svd_note = ""
        self._svd_problem = ""
        self._read_actions = False  # The SVD marks read side effects somewhere.
        self._peripherals: list[dict] = []
        self._peripheral = ""
        self._peripheral_wanted = ""  # From the settings, chosen once the SVD is there.
        self._expanded: dict | None = None
        self._expand_token = 0
        self._values: dict[int, dict] = {}
        self._read_at: dict[str, str] = {}

        self._build_header()
        self.parts = QStackedWidget()
        self.parts.addWidget(self._build_fault())
        self.parts.addWidget(self._build_peripherals())
        self.body.addWidget(self.parts, 1)
        self.dir_label.setText(self._snapshot_dir)
        self._show_elf()
        self._show_report()
        self._show_svd()
        self._show_registers()
        self._sync_part()

    # --- building --------------------------------------------------------------------------------

    def _build_header(self) -> None:
        """Title, the part switch, the state and the actions of the part in one row."""
        self.subtitle.hide()
        self.title.setToolTip(self.subtitle.text())
        self.header.setStretch(0, 0)
        self.header.insertWidget(1, vline())
        self.part = Segmented(["故障", "外设"])
        self.part.setToolTip("故障：读取快照并分析；外设：按 SVD 查看寄存器")
        self.part.changed.connect(lambda _: self._sync_part())
        self.header.insertWidget(2, self.part)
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
        self.header.insertLayout(3, state, 1)
        self.open_button = button(
            "打开快照…", self._open_dialog, icon_name="folder", tooltip="打开保存的快照，离线分析"
        )
        self.snapshot_button = button(
            "读取快照",
            self.snapshot_requested.emit,
            variant="primary",
            icon_name="capture",
            tooltip="暂停 CPU 读取内核与故障寄存器、栈和代码，读完恢复运行；未连接时以附加方式连接",
        )
        self.panel_button = button("设置", variant="toggle", tooltip="ELF、读取选项和快照目录")
        self.panel_button.setCheckable(True)
        self.panel_button.setChecked(True)
        icons.bind(self.panel_button, "settings", "text_secondary", checked_role="accent")
        self.panel_button.toggled.connect(self._panel_toggled)
        self.read_button = button(
            "读取",
            self._read_current,
            variant="primary",
            icon_name="refresh",
            tooltip="读取当前外设中可读的寄存器，不暂停 CPU；有读取副作用的寄存器要单独确认",
        )
        for widget in (self.open_button, self.snapshot_button, self.panel_button, self.read_button):
            self.header_actions.addWidget(widget)

    def _build_fault(self) -> QWidget:
        part = QWidget()
        row = QHBoxLayout(part)
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(16)
        self.report_area = QScrollArea()
        self.report_area.setWidgetResizable(True)
        self.report_area.setFrameShape(QFrame.Shape.NoFrame)
        self.report_area.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        body = QWidget()
        body.setObjectName("diagReportBody")
        layout = QVBoxLayout(body)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(12)
        self.empty_card = self._build_empty()
        self.summary_card = self._build_summary()
        self.faults_card, self.faults_box = self._section("故障寄存器")
        self.frame_card, self.frame_box = self._section("异常栈帧")
        self.trace_card = self._build_trace()
        self.check_card, self.check_box = self._section("ELF 核对")
        self.unreadable_card, self.unreadable_box = self._section("读不到的寄存器")
        self.values_card = self._build_values()
        for widget in (
            self.empty_card,
            self.summary_card,
            self.faults_card,
            self.frame_card,
            self.trace_card,
            self.check_card,
            self.unreadable_card,
            self.values_card,
        ):
            layout.addWidget(widget)
        layout.addStretch(1)
        self.report_area.setWidget(body)
        row.addWidget(self.report_area, 1)
        self.panel = self._build_panel()
        row.addWidget(self.panel)
        return part

    @staticmethod
    def _section(title: str) -> tuple[QFrame, QVBoxLayout]:
        frame, layout = card(margins=(18, 14, 18, 14), spacing=8)
        layout.addWidget(label(title, "title"))
        box = QVBoxLayout()
        box.setSpacing(6)
        layout.addLayout(box)
        return frame, box

    def _build_empty(self) -> QFrame:
        frame, layout = card(margins=(24, 22, 24, 22), spacing=12)
        layout.addWidget(label("读取或打开快照", "title"))
        self.empty_text = label("", "secondary", wrap=True)
        layout.addWidget(self.empty_text)
        row = QHBoxLayout()
        row.setSpacing(8)
        self.empty_snapshot = button(
            "读取快照", self.snapshot_requested.emit, variant="primary", icon_name="capture"
        )
        self.empty_open = button("打开快照…", self._open_dialog, icon_name="folder")
        row.addWidget(self.empty_snapshot)
        row.addWidget(self.empty_open)
        row.addStretch(1)
        layout.addLayout(row)
        return frame

    def _build_summary(self) -> QFrame:
        frame, layout = card(margins=(18, 16, 18, 16), spacing=10)
        head = QHBoxLayout()
        head.setSpacing(10)
        self.kind_pill = Pill("", "neutral")
        head.addWidget(self.kind_pill, 0, Qt.AlignmentFlag.AlignVCenter)
        self.report_title = label("", "name", wrap=True)
        self.report_title.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        head.addWidget(self.report_title, 1)
        self.save_button = button("保存快照", self.save_current, icon_name="save")
        self.export_button = button(
            "导出报告…", self._export_dialog, icon_name="file", tooltip="保存为文本报告，便于反馈问题"
        )
        head.addWidget(self.save_button, 0, Qt.AlignmentFlag.AlignTop)
        head.addWidget(self.export_button, 0, Qt.AlignmentFlag.AlignTop)
        layout.addLayout(head)
        grid = QGridLayout()
        grid.setHorizontalSpacing(14)
        grid.setVerticalSpacing(6)
        self.facts: dict[str, QLabel] = {}
        for row, (key, name, role) in enumerate(
            (
                ("exception", "异常", "secondary"),
                ("location", "位置", "monoStrong"),
                ("instruction", "指令", "monoStrong"),
                ("source", "快照", "secondary"),
            )
        ):
            grid.addWidget(label(name, "key"), row, 0, Qt.AlignmentFlag.AlignTop)
            value = label("", role, wrap=True)
            value.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
            grid.addWidget(value, row, 1)
            self.facts[key] = value
        grid.setColumnStretch(1, 1)
        layout.addLayout(grid)
        self.notes_box = QVBoxLayout()
        self.notes_box.setSpacing(4)
        layout.addLayout(self.notes_box)
        return frame

    def _build_trace(self) -> QFrame:
        frame, layout = card(margins=(18, 14, 18, 14), spacing=8)
        head = QHBoxLayout()
        head.setSpacing(8)
        head.addWidget(label("回溯", "title"))
        self.trace_count = label("", "muted")
        head.addWidget(self.trace_count)
        head.addStretch(1)
        self.basis_button = button("展开依据", variant="toggle", tooltip="每一帧是根据什么得到的")
        self.basis_button.setCheckable(True)
        icons.bind(self.basis_button, "down", "text_secondary", checked_role="accent")
        self.basis_button.toggled.connect(self._basis_toggled)
        head.addWidget(self.basis_button)
        layout.addLayout(head)
        self.trace = QTreeWidget()
        self.trace.setObjectName("traceTree")
        self.trace.setColumnCount(4)
        self.trace.setHeaderLabels(["帧", "地址", "函数", "源码"])
        self.trace.setRootIsDecorated(True)
        self.trace.setUniformRowHeights(True)
        self.trace.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self.trace.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.trace.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.trace.setSizeAdjustPolicy(QAbstractScrollArea.SizeAdjustPolicy.AdjustToContents)
        self.trace.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.trace.customContextMenuRequested.connect(self._trace_menu)
        header = self.trace.header()
        header.setStretchLastSection(False)
        header.setDefaultAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
        for column, mode in (
            (0, QHeaderView.ResizeMode.ResizeToContents),
            (1, QHeaderView.ResizeMode.ResizeToContents),
            (2, QHeaderView.ResizeMode.Stretch),
            (3, QHeaderView.ResizeMode.ResizeToContents),
        ):
            header.setSectionResizeMode(column, mode)
        layout.addWidget(self.trace)
        self.stop_label = label("", "hint", wrap=True)
        self.stop_label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        layout.addWidget(self.stop_label)
        return frame

    def _build_values(self) -> QFrame:
        frame, layout = card(margins=(18, 14, 18, 14), spacing=8)
        head = QHBoxLayout()
        head.addWidget(label("全部寄存器", "title"))
        head.addWidget(label("内核寄存器和系统控制块的原始值", "muted"))
        head.addStretch(1)
        self.values_button = button("显示", variant="toggle", tooltip="显示快照中的全部寄存器值")
        self.values_button.setCheckable(True)
        self.values_button.toggled.connect(lambda _: self._show_values_grid())
        head.addWidget(self.values_button)
        layout.addLayout(head)
        self.values_box = QVBoxLayout()
        self.values_box.setSpacing(6)
        layout.addLayout(self.values_box)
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
        body.setObjectName("diagPanelBody")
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
        self.use_watch = button(
            "使用变量页的 ELF",
            lambda: self.set_elf(self._shared["watch"]),
            variant="ghost",
            icon_name="chart",
        )
        self.use_rtt = button(
            "使用 RTT 页的 ELF",
            lambda: self.set_elf(self._shared["rtt"]),
            variant="ghost",
            icon_name="terminal",
        )
        self.use_program = button(
            "使用烧录页的固件",
            lambda: self.set_elf(self._shared["program"]),
            variant="ghost",
            icon_name="download",
        )
        for widget in (self.use_watch, self.use_rtt, self.use_program):
            widget.hide()
            layout.addWidget(widget, 0, Qt.AlignmentFlag.AlignLeft)
        self.elf_status = label("", "muted", wrap=True)
        layout.addWidget(self.elf_status)
        layout.addWidget(divider())

        layout.addWidget(label("读取快照", "section"))
        self.keep_halted = QCheckBox("读取后保持暂停")
        self.keep_halted.setToolTip(
            "默认读完恢复运行，只恢复本次暂停的 CPU。要接着查看内存或外设时勾选；原本就暂停的保持暂停。"
        )
        layout.addWidget(self.keep_halted)
        stack = QHBoxLayout()
        stack.setSpacing(6)
        stack.addWidget(label("栈读取长度", "field"))
        self.stack_combo = combo()
        self.stack_combo.setMinimumContentsLength(6)  # The longest item, 16 KiB
        for value, text in STACK_CHOICES:
            self.stack_combo.addItem(text, value)
        self.stack_combo.setCurrentIndex(self.stack_combo.findData(DEFAULT_STACK))
        self.stack_combo.setToolTip("每个栈指针读取的字节数，最多读到 RAM 末尾")
        stack.addWidget(self.stack_combo)
        stack.addStretch(1)
        layout.addLayout(stack)
        layout.addWidget(
            label(
                "读取时暂停 CPU 几十毫秒。回溯提示“栈内容不在快照里”时加大长度；连接时不复位、不暂停目标。",
                "hint",
                wrap=True,
            )
        )
        layout.addWidget(divider())

        layout.addWidget(label("快照文件", "section"))
        folder = QHBoxLayout()
        folder.setSpacing(6)
        self.dir_label = ElidedLabel("", "secondary")
        folder.addWidget(self.dir_label, 1)
        folder.addWidget(button("更改…", self._choose_dir, tooltip="选择保存快照的目录"))
        folder.addWidget(
            button(callback=self._open_dir, variant="ghost", icon_name="folder", tooltip="打开快照目录")
        )
        layout.addLayout(folder)
        self.file_status = label("", "muted", wrap=True)
        self.file_status.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        layout.addWidget(self.file_status)
        layout.addStretch(1)
        area.setWidget(body)
        outer.addWidget(area)
        return panel

    def _build_peripherals(self) -> QWidget:
        part = QWidget()
        row = QHBoxLayout(part)
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(16)
        side, layout = card(margins=(14, 14, 14, 12), spacing=8)
        side.setFixedWidth(LIST_WIDTH)
        layout.addWidget(label("SVD", "section"))
        source = QHBoxLayout()
        source.setSpacing(6)
        self.svd_combo = combo(elide=True)
        self.svd_combo.setPlaceholderText("没有 SVD")
        self.svd_combo.setMinimumContentsLength(8)
        self.svd_combo.activated.connect(self._svd_chosen)
        source.addWidget(self.svd_combo, 1)
        source.addWidget(button("选择…", self._choose_svd, tooltip="打开 SVD 文件"))
        layout.addLayout(source)
        self.svd_status = label("", "muted", wrap=True)
        layout.addWidget(self.svd_status)
        self.peripheral_search = line_edit(placeholder="搜索外设或分组")
        self.peripheral_search.setClearButtonEnabled(True)
        self.peripheral_search.textChanged.connect(self._filter_peripherals)
        layout.addWidget(self.peripheral_search)
        self.peripheral_list = QTreeWidget()
        self.peripheral_list.setObjectName("peripheralList")
        self.peripheral_list.setColumnCount(2)
        self.peripheral_list.setHeaderLabels(["外设", "基址"])
        self.peripheral_list.setRootIsDecorated(False)
        self.peripheral_list.setUniformRowHeights(True)
        self.peripheral_list.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        header = self.peripheral_list.header()
        header.setStretchLastSection(False)
        header.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        header.setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
        self.peripheral_list.currentItemChanged.connect(self._peripheral_chosen)
        layout.addWidget(self.peripheral_list, 1)
        row.addWidget(side)

        main, layout = card(margins=(16, 14, 16, 12), spacing=8)
        head = QHBoxLayout()
        head.setSpacing(10)
        self.peripheral_title = label("", "title")
        head.addWidget(self.peripheral_title)
        self.peripheral_detail = ElidedLabel("", "muted", Qt.TextElideMode.ElideRight)
        self.peripheral_detail.setMinimumWidth(0)
        head.addWidget(self.peripheral_detail, 1)
        self.fields_button = button("展开字段", variant="toggle", tooltip="展开或收起所有寄存器的字段")
        self.fields_button.setCheckable(True)
        icons.bind(self.fields_button, "down", "text_secondary", checked_role="accent")
        self.fields_button.toggled.connect(self._fields_toggled)
        head.addWidget(self.fields_button)
        layout.addLayout(head)
        self.register_note = label("", "hint", wrap=True)
        layout.addWidget(self.register_note)
        self.register_stack = QStackedWidget()
        self.register_empty = label("", "muted", wrap=True)
        self.register_empty.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.register_stack.addWidget(self.register_empty)
        self.registers = QTreeWidget()
        self.registers.setObjectName("registerTree")
        self.registers.setColumnCount(5)
        self.registers.setHeaderLabels(["寄存器", "地址", "值", "复位值", "访问"])
        self.registers.setUniformRowHeights(True)
        self.registers.setAlternatingRowColors(True)
        self.registers.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self.registers.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.registers.customContextMenuRequested.connect(self._register_menu)
        self.registers.itemDoubleClicked.connect(lambda item, _column: self._read_item(item))
        header = self.registers.header()
        header.setStretchLastSection(False)
        header.setDefaultAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
        header.setSectionResizeMode(REGISTER, QHeaderView.ResizeMode.Stretch)
        for column in (ADDRESS, VALUE, RESET, ACCESS):
            header.setSectionResizeMode(column, QHeaderView.ResizeMode.ResizeToContents)
        self.register_stack.addWidget(self.registers)
        layout.addWidget(self.register_stack, 1)
        row.addWidget(main, 1)
        return part

    # --- parts and the header --------------------------------------------------------------------

    def current_part(self) -> str:
        return PARTS[max(0, self.part.currentIndex())]

    def show_part(self, part: str) -> None:
        self.part.setCurrentIndex(PARTS.index(part) if part in PARTS else FAULT)
        self._sync_part()

    def _sync_part(self) -> None:
        index = max(0, self.part.currentIndex())
        self.parts.setCurrentIndex(index)
        fault = index == FAULT
        for widget in (self.open_button, self.snapshot_button, self.panel_button):
            widget.setVisible(fault)
        self.read_button.setVisible(not fault)
        self._show_state()

    def _show_state(self) -> None:
        if self.current_part() == "fault":
            report, snapshot = self.report, self.snapshot
            if snapshot is None:
                title, level, detail = "还没有快照", "neutral", ""
                if not self._supported["snapshot"]:
                    detail = "当前后端不支持读取快照，可以打开快照文件离线分析"
            elif report is None:
                title, level, detail = "正在分析…", "accent", time_text(snapshot)
            else:
                title, level = KIND_STATE.get(report["kind"], ("无法判断", "warning"))
                parts = [report.get("title", ""), time_text(snapshot)]
                if self._snapshot_path:
                    parts.append(Path(self._snapshot_path).name)
                detail = " · ".join(part for part in parts if part)
        else:
            if self.svd is not None:
                title, level = self.svd.name or "SVD", "success"
                detail = f"{len(self._peripherals)} 个外设 · {self._svd_label()}"
            elif self._svd_note == "loading":
                title, level, detail = "正在读取 SVD…", "accent", self._svd_label()
            elif self._svd_note == "failed":
                title, level, detail = "SVD 无法使用", "danger", self._svd_problem
            else:
                title, level, detail = "没有 SVD", "neutral", "选择 SVD 文件，或连接自带 SVD 的目标"
        self.state_title.setText(title)
        self.state_dot.set_level(level)
        self.state_detail.setText(detail)

    # --- from the window -------------------------------------------------------------------------

    def set_actions(self, *, snapshot: bool, read: bool) -> None:
        """Whether a snapshot or a register read may start now (worker free, capability present)."""
        self._allowed = {"snapshot": snapshot, "read": read}
        self._sync_actions()

    def set_supported(self, snapshot: bool, read: bool) -> None:
        """False when the connected worker lacks ``core_snapshot`` or ``read_mmio``: files still open."""
        supported = {"snapshot": snapshot, "read": read}
        if supported != self._supported:
            self._supported = supported
            self._sync_actions()
            self._show_report()
            self._show_registers()

    def _sync_actions(self) -> None:
        snapshot = self._allowed["snapshot"] and self._supported["snapshot"]
        for widget in (self.snapshot_button, self.empty_snapshot):
            widget.setEnabled(snapshot)
            widget.setToolTip(
                "当前后端不支持读取快照"
                if not self._supported["snapshot"]
                else "暂停 CPU 读取内核与故障寄存器、栈和代码，读完恢复运行；未连接时以附加方式连接"
            )
        registers = (self._expanded or {}).get("registers") or []
        readable = any(readable_now(register) for register in registers)
        self.read_button.setEnabled(self._allowed["read"] and self._supported["read"] and readable)
        self.read_button.setToolTip(
            "当前后端不支持读取外设寄存器"
            if not self._supported["read"]
            else "读取当前外设中可读的寄存器，不暂停 CPU；有读取副作用的寄存器要单独确认"
        )
        has_report = self.report is not None
        self.export_button.setEnabled(has_report)
        self.save_button.setEnabled(self.snapshot is not None and not self._snapshot_path)
        self.save_button.setToolTip(
            f"已保存：{self._snapshot_path}" if self._snapshot_path else f"保存到 {self._snapshot_dir}"
        )

    def set_device(self, info: dict) -> None:
        """The connection's info: the SVD the target brings, if any. Kept after disconnecting."""
        svd = (info or {}).get("svd")
        if isinstance(svd, dict) and svd.get("source") == "pyocd" and isinstance(svd.get("name"), str):
            name = svd["name"].strip()
            if name and name != self._builtin:
                self._builtin = name
                self._sync_svd_combo()
            if name and self._svd_source is None:  # The target's own SVD comes first.
                self.load_svd({"source": "pyocd", "name": name})

    def set_watch_elf(self, path: str) -> None:
        self._shared["watch"] = path or ""
        self._sync_elf_shortcuts()

    def set_rtt_elf(self, path: str) -> None:
        self._shared["rtt"] = path or ""
        self._sync_elf_shortcuts()

    def set_program_file(self, path: str) -> None:
        self._shared["program"] = path or ""
        self._sync_elf_shortcuts()

    def refresh_colors(self) -> None:
        self._show_report()
        self._fill_peripherals()
        self._fill_registers()

    def wait(self, msecs: int = 5000) -> None:
        self.loader.wait(msecs)
        self.svd_tasks.wait(msecs)

    # --- ELF -------------------------------------------------------------------------------------

    def _shared_elf(self) -> str:
        """The ELF another page uses: the variable page's, the RTT page's or the program page's file."""
        for key in ("watch", "rtt", "program"):
            path = native_path(self._shared[key].strip())
            if path.lower().endswith(ELF_SUFFIXES):
                return path
        return ""

    def _sync_elf_shortcuts(self) -> None:
        current = self.elf_path()
        shown = {current}
        for key, widget in (("watch", self.use_watch), ("rtt", self.use_rtt), ("program", self.use_program)):
            path = native_path(self._shared[key].strip())
            show = path.lower().endswith(ELF_SUFFIXES) and path not in shown
            if show:
                shown.add(path)
            widget.setVisible(show)
            widget.setToolTip(path if show else "")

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
        self._elf_problem = ""
        self.elf = None
        if not path:
            self._elf_note = ""
            self._show_elf()
            self._analyse()
            return
        self._elf_note = "loading"
        self._show_elf()
        self._analyse()  # Waits for the ELF.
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
        self._elf_note = ""
        self._show_elf()
        self._analyse()

    def _elf_failed(self, token: int, message: str) -> None:
        if token != self._elf_token:
            return
        self._elf_note = "failed"
        self._elf_problem = message
        self._show_elf()
        self._analyse()  # Without symbols: the registers still tell the fault.

    def _show_elf(self) -> None:
        note, elf = self._elf_note, self.elf
        role = "muted"
        if note == "loading":
            text = "正在读取 ELF…"
        elif note == "failed":
            text, role = f"无法使用这个 ELF：{self._elf_problem}", "danger"
        elif elf is None:
            text = "未选择 ELF：报告只有地址，没有函数名、行号和回溯。"
        else:
            check = (self.report or {}).get("elf") or {}
            verdict = {"yes": "与芯片一致", "no": "与芯片不一致", "unknown": "无法核对"}.get(
                check.get("match")
            )
            text = f"{elf.name} · " + (verdict or "已加载")
            role = "danger" if check.get("match") == "no" else "muted"
        self.elf_status.setText(text)
        set_prop(self.elf_status, "role", role)
        self._sync_elf_shortcuts()

    # --- snapshots -------------------------------------------------------------------------------

    def snapshot_params(self) -> dict:
        """``core_snapshot`` with the options of the panel (docs/fault-api.md#快照-core_snapshot)."""
        return {
            "halt": True,
            "keep_halted": self.keep_halted.isChecked(),
            "stack_bytes": int(self.stack_combo.currentData() or DEFAULT_STACK),
            "code_bytes": CODE_BYTES,
        }

    def show_snapshot(self, snapshot: dict, path: str = "") -> None:
        """A snapshot read from the target (``path`` empty) or opened from a file; analysed in the background."""
        self.snapshot = snapshot
        self.report = None
        self._names = {}
        self._snapshot_path = path
        self._announced = False
        self.values_button.setChecked(False)
        shared = self._shared_elf() if not self.elf_path() and self._elf_note == "" else ""
        if shared:
            self.set_elf(shared)  # The ELF the other pages use; analysed once it is read.
        else:
            self._analyse()
        self._show_file()

    def _analyse(self) -> None:
        if self.snapshot is None:
            self._show_report()
            return
        self._analysis_token += 1
        token = self._analysis_token
        self.report = None
        self._analysing = True
        self._show_report()
        if self._elf_note == "loading":
            return  # Analysed when the ELF is there.
        self.loader.run(
            analyse_snapshot,
            self.snapshot,
            self.elf,
            done=lambda result: self._analysed(token, result),
            failed=lambda message, _code: self._analysis_failed(token, message),
        )

    def _analysed(self, token: int, result) -> None:
        if token != self._analysis_token:
            return
        self.report, self._names = result
        self._analysing = False
        if not self._announced:
            self._announced = True
            self.logged.emit("INFO", f"故障分析：{self.report.get('title', '')}")
        self._show_elf()
        self._show_report()

    def _analysis_failed(self, token: int, message: str) -> None:
        if token != self._analysis_token:
            return
        self._analysing = False
        self.show_banner("error", "快照无法分析", message)
        self.logged.emit("ERROR", f"快照无法分析：{message}")
        self._show_report()

    def open_snapshot(self, path: str) -> None:
        """Open a saved snapshot for analysis without the hardware."""
        path = native_path(path)
        self.show_part("fault")
        self.loader.run(
            load_snapshot,
            path,
            done=lambda snapshot: self._opened(path, snapshot),
            failed=lambda message, _code: self._open_failed(path, message),
        )

    def _opened(self, path: str, snapshot: dict) -> None:
        self.clear_banner()
        self.logged.emit("INFO", f"已打开快照：{path}")
        self.show_snapshot(snapshot, path)

    def _open_failed(self, path: str, message: str) -> None:
        self.show_banner("error", "无法打开快照", f"{message}\n{path}")
        self.logged.emit("ERROR", f"无法打开快照：{message}（{path}）")

    def _open_dialog(self) -> None:
        folder = self._snapshot_dir if Path(self._snapshot_dir).is_dir() else ""
        path, _ = QFileDialog.getOpenFileName(
            self, "打开快照", folder, "快照文件 (*.snapshot.json);;JSON 文件 (*.json);;所有文件 (*)"
        )
        if path:
            self.open_snapshot(path)

    def save_current(self) -> None:
        """Save the snapshot in the snapshot folder, named by when it was taken."""
        if self.snapshot is None:
            return
        self.save_button.setEnabled(False)
        snapshot, folder = self.snapshot, self._snapshot_dir
        self.loader.run(
            save_into,
            folder,
            snapshot,
            self.elf,
            done=lambda path: self._saved(snapshot, path),
            failed=lambda message, _code: self._save_failed(message),
        )

    def _saved(self, snapshot: dict, path) -> None:
        if snapshot is self.snapshot:
            self._snapshot_path = str(path)
        self.show_banner("success", "快照已保存", str(path), ("打开文件夹", self._open_dir))
        self.logged.emit("INFO", f"快照已保存：{path}")
        self._show_file()
        self._sync_actions()

    def _save_failed(self, message: str) -> None:
        self.show_banner("error", "保存快照失败", message)
        self.logged.emit("ERROR", f"保存快照失败：{message}")
        self._sync_actions()

    def _export_dialog(self) -> None:
        if self.report is None:
            return
        default = Path(self._snapshot_dir) / f"{snapshot_name(snapshot_time(self.snapshot))}.txt"
        path, _ = QFileDialog.getSaveFileName(self, "导出故障报告", str(default), "文本文件 (*.txt)")
        if path:
            self.export_report(path)

    def export_report(self, path: str) -> None:
        if self.report is None:
            return
        text = report_text(self.report, self.snapshot, self.elf.name if self.elf is not None else "")
        path = native_path(path)
        self.loader.run(
            write_text,
            path,
            text,
            done=lambda _: self._exported(path),
            failed=lambda message, _code: self.show_banner("error", "导出报告失败", message),
        )

    def _exported(self, path: str) -> None:
        self.show_banner("success", "报告已导出", path)
        self.logged.emit("INFO", f"故障报告已导出：{path}")

    def _choose_dir(self) -> None:
        folder = QFileDialog.getExistingDirectory(self, "选择快照目录", self._snapshot_dir)
        if folder:
            self.set_snapshot_dir(folder)

    def set_snapshot_dir(self, path: str) -> None:
        self._snapshot_dir = native_path(path) or snapshot_default()
        self.dir_label.setText(self._snapshot_dir)
        self._sync_actions()

    def snapshot_dir(self) -> str:
        return self._snapshot_dir

    def _open_dir(self) -> None:
        folder = Path(self._snapshot_dir)
        try:
            folder.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            self.show_banner("error", "无法打开快照目录", str(exc))
            return
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(folder)))

    def _show_file(self) -> None:
        if self.snapshot is None:
            text = "保存的快照可以在没有硬件时打开，与 ELF 一起重新分析。"
        elif self._snapshot_path:
            text = f"当前快照：{self._snapshot_path}"
        else:
            text = "当前快照还没有保存。"
        self.file_status.setText(text)

    # --- the report ------------------------------------------------------------------------------

    def _show_report(self) -> None:
        snapshot, report = self.snapshot, self.report
        self.empty_card.setVisible(snapshot is None)
        self.empty_text.setText(
            "读取快照会暂停 CPU 几十毫秒，读取内核寄存器、故障寄存器、栈和 PC 附近的代码，"
            "在这里给出故障原因、出错位置和调用链，然后恢复运行。没有硬件时可以打开保存的快照。"
            if self._supported["snapshot"]
            else "当前后端不支持读取快照。可以打开保存的快照，离线分析。"
        )
        self.summary_card.setVisible(snapshot is not None)
        shown = report is not None
        for widget in (self.faults_card, self.trace_card, self.check_card, self.values_card):
            widget.setVisible(shown)
        self.frame_card.setVisible(shown and report.get("frame") is not None)
        self.unreadable_card.setVisible(shown and bool(report.get("unreadable")))
        if snapshot is not None and report is None:
            self.kind_pill.set_state("分析中", "accent")
            self.report_title.setText("正在分析快照…" if self._analysing else "快照无法分析")
            for value in self.facts.values():
                value.setText("")
            self.facts["source"].setText(self._source_text())
            self._fill_notes([])
        elif report is not None:
            self._fill_summary(report)
            self._fill_faults(report)
            self._fill_frame(report)
            self._fill_trace(report["backtrace"])
            self._fill_check(report)
            self._fill_unreadable(report)
            self._show_values_grid()
        self._sync_actions()
        self._show_state()

    def _source_text(self) -> str:
        snapshot = self.snapshot or {}
        probe = snapshot.get("probe") or {}
        parts = [time_text(snapshot), str(snapshot.get("target") or "")]
        if probe.get("probe_id"):
            parts.append(str(probe["probe_id"]))
        before = snapshot.get("state_before")
        if before:
            halted = "暂停后读取" if snapshot.get("halted") else "没有暂停"
            after = state_label(snapshot.get("state_after") or "")[0]
            parts.append(f"读取前{state_label(before)[0]}，{halted}，读取后{after}")
        if snapshot.get("security_state"):
            parts.append("安全状态" if snapshot["security_state"] == "secure" else "非安全状态")
        return " · ".join(part for part in parts if part)

    def _fill_summary(self, report: dict) -> None:
        self.kind_pill.set_state(
            KIND_TEXT.get(report["kind"], report["kind"]), KIND_PILL.get(report["kind"], "warning")
        )
        self.report_title.setText(report.get("title", ""))
        exception = report.get("exception")
        if exception:
            text = f"{exception['number']} · {exception['name']}"
            if exception.get("escalated"):
                text += "（由可配置故障升级）"
        else:
            text = "没有处理中的异常（线程模式）"
        self.facts["exception"].setText(text)
        if report["kind"] == "lockup":
            location = "锁死：PC 是固定的锁死地址"
        else:
            location = place_text(report.get("location"))
        self.facts["location"].setText(location)
        instruction = report.get("instruction")
        if instruction:
            self.facts["instruction"].setText(f"{instruction['text']}    ({instruction['bytes']})")
            self.facts["instruction"].setToolTip("")
        else:
            self.facts["instruction"].setText("—")
            self.facts["instruction"].setToolTip("需要与芯片一致的 ELF")
        self.facts["source"].setText(self._source_text())
        self._fill_notes(report.get("notes") or [])

    def _fill_notes(self, notes: list[str]) -> None:
        clear(self.notes_box)
        for note in notes:
            text = label(f"• {note}", "hint", wrap=True)
            text.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
            self.notes_box.addWidget(text)

    def _fill_faults(self, report: dict) -> None:
        clear(self.faults_box)
        grid = QGridLayout()
        grid.setHorizontalSpacing(14)
        grid.setVerticalSpacing(4)
        row = 0
        entries = list(report["faults"])
        if report.get("debug"):
            entries.append(report["debug"])
        for entry in entries:
            name = label(entry["register"], "monoStrong")
            value = label(hex32(entry["value"]), "mono")
            grid.addWidget(name, row, 0)
            grid.addWidget(value, row, 1)
            if entry["register"] == "DFSR":
                grid.addWidget(label("调试暂停的原因，不是故障", "muted"), row, 2)
            row += 1
            for bit in entry["bits"]:
                name = label(bit, "mono")
                name.setContentsMargins(16, 0, 0, 0)
                grid.addWidget(name, row, 0)
                grid.addWidget(label(bit_text(bit), "secondary", wrap=True), row, 1, 1, 2)
                row += 1
        for entry in report["fault_addresses"]:
            grid.addWidget(label(entry["register"], "monoStrong"), row, 0)
            grid.addWidget(label(hex32(entry["value"]), "mono"), row, 1)
            grid.addWidget(
                label(
                    "有效" if entry["valid"] else "无效（VALID 位为 0），只作参考",
                    "secondary" if entry["valid"] else "muted",
                ),
                row,
                2,
            )
            row += 1
        grid.setColumnStretch(2, 1)
        if row:
            self.faults_box.addLayout(grid)
        else:
            architecture = ((self.snapshot or {}).get("core") or {}).get("architecture")
            text = (
                "这个内核没有可配置故障状态寄存器（CFSR、HFSR），故障只有 HardFault。"
                if architecture in BASELINE
                else "故障状态寄存器中没有置位的原因位。"
            )
            self.faults_box.addWidget(label(text, "secondary", wrap=True))

    def _fill_frame(self, report: dict) -> None:
        clear(self.frame_box)
        frame = report.get("frame")
        if not frame:
            return
        parts = [frame["stack"]]
        if frame.get("security"):
            parts.append("安全" if frame["security"] == "secure" else "非安全")
        parts.append("基本栈帧" if frame["type"] == "basic" else "扩展栈帧（含浮点寄存器）")
        if frame.get("additional_state"):
            parts.append("含附加状态")
        if frame.get("padding"):
            parts.append("有对齐填充")
        parts += [
            f"EXC_RETURN {hex32(frame['exc_return'])}",
            f"栈帧地址 {hex32(frame['address'])}",
            f"被打断时 SP {hex32(frame['sp_before'])}",
        ]
        summary = label(" · ".join(parts), "secondary", wrap=True)
        summary.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.frame_box.addWidget(summary)
        grid = QGridLayout()
        grid.setHorizontalSpacing(10)
        grid.setVerticalSpacing(4)
        registers = frame["registers"]
        for index, name in enumerate(FRAME_REGISTERS):
            row, column = divmod(index, 4)
            value = registers.get(name)
            text = hex32(value)
            if name in self._names:
                text += f"  {self._names[name]}"
            grid.addWidget(label(name.upper() if name != "xpsr" else "xPSR", "key"), row, column * 2)
            shown = label(text, "monoStrong")
            shown.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
            grid.addWidget(shown, row, column * 2 + 1)
        for column in range(4):
            grid.setColumnStretch(column * 2 + 1, 1)
        self.frame_box.addLayout(grid)

    def _fill_trace(self, backtrace: dict) -> None:
        tree = self.trace
        tree.clear()
        colors = theme.current()
        mono = mono_font(12)
        frames = backtrace.get("frames") or []
        for frame in frames:
            if frame["kind"] == "exception":
                item = QTreeWidgetItem([f"#{frame['index']}  ── {exception_text(frame)}"])
                item.setForeground(0, QColor(colors.warning))
            else:
                function = frame.get("function")
                offset = frame.get("offset") or 0
                name = function + (f"+0x{offset:X}" if offset else "") if function else "（未知函数）"
                source = f"{frame['file']}:{frame['line']}" if frame.get("file") else "—"
                item = QTreeWidgetItem([f"#{frame['index']}", hex32(frame["pc"]), name, source])
                item.setFont(1, mono)
                item.setForeground(1, QColor(colors.text_secondary))
                if not function:
                    item.setForeground(2, QColor(colors.text_muted))
            tree.addTopLevelItem(item)
            if frame["kind"] == "exception":
                item.setFirstColumnSpanned(True)
            basis = QTreeWidgetItem([f"依据：{basis_text(frame)}"])
            basis.setForeground(0, QColor(colors.text_muted))
            item.addChild(basis)
            basis.setFirstColumnSpanned(True)
        functions = sum(1 for frame in frames if frame["kind"] == "function")
        self.trace_count.setText(f"{functions} 层调用" if functions else "")
        stop = backtrace.get("stop")
        self.stop_label.setText(f"停止：{stop_text(stop)}" if stop else "")
        self.stop_label.setVisible(bool(stop))
        self._basis_toggled(self.basis_button.isChecked())

    def _basis_toggled(self, on: bool) -> None:
        self.basis_button.setText("收起依据" if on else "展开依据")
        if on:
            self.trace.expandAll()
        else:
            self.trace.collapseAll()

    def _trace_menu(self, position: QPoint) -> None:
        menu = QMenu(self)
        menu.addAction("复制回溯", self._copy_trace)
        menu.exec(self.trace.viewport().mapToGlobal(position))

    def _copy_trace(self) -> None:
        lines = []
        for index in range(self.trace.topLevelItemCount()):
            item = self.trace.topLevelItem(index)
            lines.append("  ".join(part for part in (item.text(c) for c in range(4)) if part))
            for child in range(item.childCount()):
                lines.append(f"    {item.child(child).text(0)}")
        if self.stop_label.text():
            lines.append(self.stop_label.text())
        QGuiApplication.clipboard().setText("\n".join(lines))

    def _fill_check(self, report: dict) -> None:
        clear(self.check_box)
        check = report.get("elf")
        recorded = (self.snapshot or {}).get("elf")
        if check is None:
            text, role = "未加载 ELF：报告没有函数名、行号和回溯。在右侧选择固件的 ELF。", "hint"
            if isinstance(recorded, dict) and recorded.get("name"):
                text += f"保存快照时用的是 {recorded['name']}。"
        else:
            name = self.elf.name if self.elf is not None else "ELF"
            ranges = "、".join(
                f"{'向量表' if item['role'] == 'vectors' else 'PC 附近的代码'} {hex32(item['address'])}"
                f"（{item['length']} 字节）"
                for item in check.get("checked") or []
            )
            if check["match"] == "yes":
                text, role = f"{name} 与芯片一致：核对了{ranges}。", "secondary"
            elif check["match"] == "no":
                text = f"{name} 与芯片中的内容在 {hex32(check.get('address'))} 不一致：符号、行号和回溯可能不可靠。"
                role = "danger"
            else:
                text, role = "核对的地址不在 ELF 的加载内容中，无法确认 ELF 与芯片一致。", "hint"
        line = label(text, role, wrap=True)
        line.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.check_box.addWidget(line)
        if isinstance(recorded, dict) and recorded.get("sha256") and self.elf is not None:
            if recorded["sha256"] != self.elf.sha256:
                self.check_box.addWidget(
                    label(
                        f"保存快照时用的 ELF 是 {recorded.get('name', '')}，与现在选择的 {self.elf.name} 不是同一个文件。",
                        "danger",
                        wrap=True,
                    )
                )

    def _fill_unreadable(self, report: dict) -> None:
        clear(self.unreadable_box)
        for group in report.get("unreadable") or []:
            names = group["names"]
            reason = UNREADABLE_TEXT.get(group["reason"], group["reason"])
            shown = f"{len(names)} 个寄存器" if group["reason"] == "running" else "、".join(names)
            self.unreadable_box.addWidget(label(f"{reason}：{shown}", "secondary", wrap=True))
        for name, message in ((self.snapshot or {}).get("errors") or {}).items():
            self.unreadable_box.addWidget(label(f"{name}：{message}", "muted", wrap=True))

    def _show_values_grid(self) -> None:
        clear(self.values_box)
        self.values_button.setText("收起" if self.values_button.isChecked() else "显示")
        if not self.values_button.isChecked() or self.snapshot is None:
            return
        snapshot = self.snapshot
        groups = [
            ("内核寄存器", snapshot.get("registers") or {}),
            ("系统寄存器", {name.upper(): value for name, value in (snapshot.get("system") or {}).items()}),
        ]
        if snapshot.get("system_ns"):
            groups.append(
                (
                    "系统寄存器（非安全视图）",
                    {name.upper(): value for name, value in snapshot["system_ns"].items()},
                )
            )
        for title, values in groups:
            self.values_box.addWidget(label(title, "section"))
            grid = QGridLayout()
            grid.setHorizontalSpacing(10)
            grid.setVerticalSpacing(2)
            for index, (name, value) in enumerate(values.items()):
                row, column = divmod(index, 4)
                grid.addWidget(label(name, "key"), row, column * 2)
                shown = label(hex32(value), "monoStrong")
                shown.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
                grid.addWidget(shown, row, column * 2 + 1)
            for column in range(4):
                grid.setColumnStretch(column * 2 + 1, 1)
            if not values:
                self.values_box.addWidget(label("没有读到", "muted"))
            self.values_box.addLayout(grid)

    # --- SVD -------------------------------------------------------------------------------------

    def _svd_label(self) -> str:
        source = self._svd_source or {}
        if source.get("source") == "pyocd":
            return f"pyOCD 自带 {source.get('name', '')}"
        if source.get("source") == "file":
            return Path(source.get("path", "")).name
        return ""

    def _sync_svd_combo(self) -> None:
        box = self.svd_combo
        box.blockSignals(True)
        box.clear()
        if self._builtin:
            box.addItem(f"{self._builtin}（目标自带）", {"source": "pyocd", "name": self._builtin})
        if self._svd_file:
            box.addItem(f"{Path(self._svd_file).name}（文件）", {"source": "file", "path": self._svd_file})
        current = self._svd_source
        box.setCurrentIndex(next((i for i in range(box.count()) if box.itemData(i) == current), -1))
        source = current or {}
        box.setToolTip(source.get("path") or source.get("name") or "选择 SVD 文件，或连接自带 SVD 的目标")
        box.blockSignals(False)

    def _svd_chosen(self, index: int) -> None:
        source = self.svd_combo.itemData(index)
        if isinstance(source, dict) and source != self._svd_source:
            self.load_svd(source)

    def _choose_svd(self) -> None:
        start = self._svd_file or ""
        path, _ = QFileDialog.getOpenFileName(
            self, "选择 SVD 文件", start, "SVD 文件 (*.svd *.xml);;所有文件 (*)"
        )
        if path:
            self.load_svd({"source": "file", "path": path})

    def load_svd(self, source: dict) -> None:
        """Load ``{"source": "pyocd", "name"}`` (pyOCD's own) or ``{"source": "file", "path"}``."""
        if source.get("source") == "file":
            source = {"source": "file", "path": native_path(str(source.get("path") or ""))}
            self._svd_file = source["path"]
        else:
            source = {"source": "pyocd", "name": str(source.get("name") or "")}
            self._builtin = self._builtin or source["name"]
        self._svd_source = source
        self._svd_token += 1
        token = self._svd_token
        self._svd_note, self._svd_problem = "loading", ""
        self.svd = None
        self._peripherals = []
        self._expanded = None
        self._values.clear()
        self._read_at.clear()
        self._sync_svd_combo()
        self._fill_peripherals()
        self._show_svd()
        self._show_registers()
        self.svd_tasks.run(
            open_svd,
            source,
            done=lambda result: self._svd_loaded(token, result),
            failed=lambda message, _code: self._svd_failed(token, message),
        )

    def _svd_loaded(self, token: int, result) -> None:
        if token != self._svd_token:
            return
        self.svd, self._peripherals, self._read_actions = result
        self._svd_note = ""
        self.logged.emit("INFO", f"已加载 SVD：{self._svd_label()}，{len(self._peripherals)} 个外设")
        self._fill_peripherals()
        self._show_svd()
        wanted = self._peripheral_wanted or self._peripheral
        self._peripheral_wanted = ""
        names = [entry["name"] for entry in self._peripherals]
        self.select_peripheral(wanted if wanted in names else (names[0] if names else ""))

    def _svd_failed(self, token: int, message: str) -> None:
        if token != self._svd_token:
            return
        self._svd_note, self._svd_problem = "failed", message
        self.logged.emit("ERROR", f"SVD 无法使用：{message}")
        self._show_svd()
        self._show_registers()

    def _show_svd(self) -> None:
        role = "muted"
        if self._svd_note == "loading":
            text = "正在读取 SVD…"
        elif self._svd_note == "failed":
            text, role = f"无法使用：{self._svd_problem}", "danger"
        elif self.svd is None:
            text = "连接自带 SVD 的目标（如 nRF54L15）后自动加载；其它目标请选择 SVD 文件。"
        else:
            text = f"{self.svd.name} · {len(self._peripherals)} 个外设"
        self.svd_status.setText(text)
        set_prop(self.svd_status, "role", role)
        self.peripheral_search.setEnabled(self.svd is not None)
        self._show_state()

    def _fill_peripherals(self) -> None:
        tree = self.peripheral_list
        tree.blockSignals(True)
        tree.clear()
        muted = QColor(theme.current().text_muted)
        mono = mono_font(12)
        current = None
        for entry in self._peripherals:
            item = QTreeWidgetItem([entry["name"], hex32(entry["base"])])
            item.setData(0, Qt.ItemDataRole.UserRole, entry["name"])
            tip = [entry["description"]] if entry["description"] else []
            if entry["group"]:
                tip.append(f"分组：{entry['group']}")
            if entry["derived_from"]:
                tip.append(f"派生自 {entry['derived_from']}")
            item.setToolTip(0, "\n".join(tip))
            item.setFont(1, mono)
            item.setForeground(1, muted)
            tree.addTopLevelItem(item)
            if entry["name"] == self._peripheral:
                current = item
        if current is not None:
            tree.setCurrentItem(current)
        tree.blockSignals(False)
        self._filter_peripherals(self.peripheral_search.text())

    def _filter_peripherals(self, text: str) -> None:
        wanted = text.strip().lower()
        by_name = {entry["name"]: entry for entry in self._peripherals}
        for index in range(self.peripheral_list.topLevelItemCount()):
            item = self.peripheral_list.topLevelItem(index)
            entry = by_name.get(item.data(0, Qt.ItemDataRole.UserRole)) or {}
            haystack = " ".join(str(entry.get(key) or "") for key in ("name", "group", "description")).lower()
            item.setHidden(bool(wanted) and wanted not in haystack)

    def visible_peripherals(self) -> list[str]:
        tree = self.peripheral_list
        return [
            tree.topLevelItem(i).text(0)
            for i in range(tree.topLevelItemCount())
            if not tree.topLevelItem(i).isHidden()
        ]

    def _peripheral_chosen(self, current, _previous) -> None:
        if current is not None:
            self.select_peripheral(current.data(0, Qt.ItemDataRole.UserRole))

    def select_peripheral(self, name: str) -> None:
        """Show ``name``'s registers; expanded in the background the first time."""
        if self.svd is None or not name:
            self._peripheral = name or ""
            self._expanded = None
            self._show_registers()
            return
        tree = self.peripheral_list
        for index in range(tree.topLevelItemCount()):
            item = tree.topLevelItem(index)
            if item.data(0, Qt.ItemDataRole.UserRole) == name and tree.currentItem() is not item:
                tree.blockSignals(True)
                tree.setCurrentItem(item)
                tree.blockSignals(False)
        if name == self._peripheral and self._expanded is not None:
            return
        self._peripheral = name
        self._expanded = None
        self._expand_token += 1
        token = self._expand_token
        self._show_registers()
        self.svd_tasks.run(
            self.svd.peripheral,
            name,
            done=lambda expanded: self._peripheral_expanded(token, expanded),
            failed=lambda message, _code: self._expand_failed(token, message),
        )

    def _peripheral_expanded(self, token: int, expanded: dict) -> None:
        if token != self._expand_token:
            return
        self._expanded = expanded
        self._show_registers()

    def _expand_failed(self, token: int, message: str) -> None:
        if token != self._expand_token:
            return
        self._expanded = None
        self.show_banner("error", f"无法展开 {self._peripheral}", message)
        self._show_registers()

    def peripheral(self) -> str:
        return self._peripheral

    # --- registers -------------------------------------------------------------------------------

    def _show_registers(self) -> None:
        expanded = self._expanded
        name = self._peripheral
        if self.svd is None:
            empty = (
                "SVD 无法使用，请选择其它 SVD 文件。"
                if self._svd_note == "failed"
                else "正在读取 SVD…"
                if self._svd_note == "loading"
                else "加载 SVD 后在这里查看外设寄存器：连接自带 SVD 的目标时自动加载，其它目标请在左侧选择 SVD 文件。"
            )
        elif not name:
            empty = "在左侧选择外设。"
        elif expanded is None:
            empty = f"正在展开 {name}…"
        else:
            empty = ""
        self.peripheral_title.setText(name if self.svd is not None and name else "外设寄存器")
        if expanded is not None:
            parts = [f"基址 {hex32(expanded['base'])}"]
            if expanded.get("group"):
                parts.append(f"分组 {expanded['group']}")
            if expanded.get("derived_from"):
                parts.append(f"派生自 {expanded['derived_from']}")
            parts.append(f"{len(expanded['registers'])} 个寄存器")
            self.peripheral_detail.setText(" · ".join(parts))
        else:
            self.peripheral_detail.setText("")
        self.register_empty.setText(empty)
        self.register_stack.setCurrentIndex(0 if empty else 1)
        self.fields_button.setEnabled(not empty)
        self._fill_registers()
        self._show_register_note()
        self._sync_actions()

    def _fill_registers(self) -> None:
        tree = self.registers
        tree.clear()
        expanded = self._expanded
        if expanded is None:
            return
        mono = mono_font(12)
        colors = theme.current()
        items = []
        for index, register in enumerate(expanded["registers"]):
            item = QTreeWidgetItem(
                [
                    short_path(register, self._peripheral),
                    hex32(register["address"]),
                    "",
                    sized_hex(register["reset"], register["size"]),
                    ACCESS_TEXT.get(register["access"], register["access"]),
                ]
            )
            item.setData(REGISTER, Qt.ItemDataRole.UserRole, index)
            item.setToolTip(REGISTER, register["path"])
            for column in (ADDRESS, VALUE, RESET):
                item.setFont(column, mono)
            item.setForeground(ADDRESS, QColor(colors.text_secondary))
            item.setForeground(RESET, QColor(colors.text_muted))
            for field in register["fields"]:
                child = QTreeWidgetItem([f"{field['name']} {bits_text(field)}", "", "", "", ""])
                child.setForeground(REGISTER, QColor(colors.text_secondary))
                child.setText(RESET, field_text(field, register["reset"]))
                child.setForeground(RESET, QColor(colors.text_muted))
                item.addChild(child)
            items.append(item)
        tree.addTopLevelItems(items)
        self._fill_values()
        if self.fields_button.isChecked():
            tree.expandAll()

    def _fill_values(self) -> None:
        """The value column from what was read; fields decode the value with their enumerated names."""
        expanded = self._expanded
        if expanded is None:
            return
        colors = theme.current()
        tree = self.registers
        registers = expanded["registers"]
        for index in range(tree.topLevelItemCount()):
            item = tree.topLevelItem(index)
            register = registers[item.data(REGISTER, Qt.ItemDataRole.UserRole)]
            text, tip, color, value = self._value_cell(register)
            item.setText(VALUE, text)
            item.setToolTip(VALUE, tip)
            item.setForeground(VALUE, QColor(getattr(colors, color)))
            font = item.font(VALUE)
            font.setBold(value is not None and value != register["reset"] & ((1 << register["size"]) - 1))
            item.setFont(VALUE, font)
            for position, field in enumerate(register["fields"]):
                child = item.child(position)
                if child is not None:
                    child.setText(VALUE, field_text(field, value) if value is not None else "")

    def _value_cell(self, register: dict) -> tuple[str, str, str, int | None]:
        """Text, tooltip, colour role and value (None when there is none) of a register's value cell."""
        read = self._values.get(register["address"])
        if not register["readable"]:
            return "只写", "只写寄存器，不读取", "text_muted", None
        if register["size"] not in MMIO_WIDTHS or register["address"] % (register["size"] // 8):
            return "—", f"{register['size']} 位宽度或地址不对齐，不读取", "text_muted", None
        if read is not None and read.get("width") == register["size"]:
            if "value" in read:
                value = read["value"] & ((1 << register["size"]) - 1)
                return sized_hex(value, register["size"]), "", "text", value
            error = MMIO_ERRORS.get(read.get("error", ""), "读取出错")
            return error, read.get("message", ""), "danger", None
        if register["read_action"]:
            return (
                "未读（有副作用）",
                f"读取会改变设备状态（{register['read_action']}）：右键或双击单独读取",
                "warning",
                None,
            )
        return "—", "还没有读取", "text_muted", None

    def _show_register_note(self) -> None:
        expanded = self._expanded
        if expanded is None or self.svd is None:
            self.register_note.hide()
            return
        registers = expanded["registers"]
        parts = []
        when = self._read_at.get(self._peripheral)
        if when:
            parts.append(f"读取于 {when}")
        effects = [r for r in registers if r["readable"] and r["read_action"]]
        if effects:
            parts.append(f"{len(effects)} 个寄存器有读取副作用，“读取”时跳过，需要时右键或双击单独读取")
        elif not self._read_actions:
            parts.append("SVD 未标注读取副作用：读取 FIFO 或读后清除的寄存器仍可能改变设备状态")
        write_only = sum(1 for r in registers if not r["readable"])
        if write_only:
            parts.append(f"{write_only} 个只写寄存器不读取")
        self.register_note.setText("；".join(parts) + "。" if parts else "")
        self.register_note.setVisible(bool(parts))

    def _fields_toggled(self, on: bool) -> None:
        self.fields_button.setText("收起字段" if on else "展开字段")
        if on:
            self.registers.expandAll()
        else:
            self.registers.collapseAll()

    def read_params(self) -> list[dict]:
        """``read_mmio`` registers for “读取”: the shown peripheral's readable ones, side effects excluded."""
        expanded = self._expanded
        if self.svd is None or expanded is None:
            raise ToolError("请先加载 SVD 并选择外设")
        wanted = list(
            dict.fromkeys((r["address"], r["size"]) for r in expanded["registers"] if readable_now(r))
        )
        if not wanted:
            raise ToolError(f"{self._peripheral} 中没有可以直接读取的寄存器")
        return [{"address": address, "width": width} for address, width in wanted]

    def _read_current(self) -> None:
        if not self.read_button.isEnabled():
            return
        try:
            registers = self.read_params()
        except ToolError as exc:
            self.show_banner("error", "无法读取", str(exc))
            return
        self.read_requested.emit(registers)

    def _register_at(self, item) -> dict | None:
        if item is None or self._expanded is None:
            return None
        top = item.parent() or item
        index = top.data(REGISTER, Qt.ItemDataRole.UserRole)
        return self._expanded["registers"][index] if isinstance(index, int) else None

    def _read_item(self, item) -> None:
        register = self._register_at(item)
        if register is not None:
            self.read_register(register)

    def read_register(self, register: dict) -> bool:
        """Read one register; one with a read side effect only after the operator confirms."""
        if not (self._allowed["read"] and self._supported["read"]):
            return False
        if not register["readable"] or register["size"] not in MMIO_WIDTHS:
            return False
        if register["address"] % (register["size"] // 8):
            return False
        if register["read_action"] and not self.confirm_side_effect(register):
            return False
        self.read_requested.emit([{"address": register["address"], "width": register["size"]}])
        return True

    def confirm_side_effect(self, register: dict) -> bool:
        answer = QMessageBox.question(
            self,
            "读取有副作用的寄存器",
            f"SVD 标注 {register['path']} 的读取有副作用（{register['read_action']}）："
            "读取可能清除状态位，或取走 FIFO 中的数据。\n\n确定要读取吗？",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        return answer == QMessageBox.StandardButton.Yes

    def _register_menu(self, position: QPoint) -> None:
        item = self.registers.itemAt(position)
        register = self._register_at(item)
        if register is None:
            return
        menu = QMenu(self)
        read = menu.addAction("读取此寄存器", lambda: self.read_register(register))
        read.setEnabled(self._allowed["read"] and self._supported["read"] and register["readable"])
        menu.addAction("复制地址", lambda: QGuiApplication.clipboard().setText(hex32(register["address"])))
        value = self._values.get(register["address"]) or {}
        if "value" in value:
            menu.addAction(
                "复制值",
                lambda: QGuiApplication.clipboard().setText(sized_hex(value["value"], register["size"])),
            )
        menu.exec(self.registers.viewport().mapToGlobal(position))

    def show_values(self, result: dict) -> None:
        """A ``read_mmio`` answer: values and failures by address, kept while the SVD stays."""
        for entry in result.get("values") or []:
            if isinstance(entry, dict) and isinstance(entry.get("address"), int):
                self._values[entry["address"]] = entry
        if self._peripheral:
            self._read_at[self._peripheral] = datetime.now().strftime("%H:%M:%S")
        self._fill_values()
        self._show_register_note()

    # --- the panel and the page's size -----------------------------------------------------------

    def resizeEvent(self, event) -> None:  # noqa: N802
        super().resizeEvent(event)
        narrow = event.size().width() < NARROW_WIDTH
        if narrow != self._narrow:  # The report keeps its room.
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

    # --- files dropped on the page ---------------------------------------------------------------

    @staticmethod
    def _dropped(event) -> str:
        urls = event.mimeData().urls()
        if len(urls) != 1 or not urls[0].isLocalFile():
            return ""
        path = native_path(urls[0].toLocalFile())
        return path if path.lower().endswith(ELF_SUFFIXES + SVD_SUFFIXES + SNAPSHOT_SUFFIXES) else ""

    def dragEnterEvent(self, event) -> None:  # noqa: N802
        if self._dropped(event):
            event.acceptProposedAction()
        else:
            event.ignore()  # Firmware goes on to the window, which opens it on the program page.

    def dragMoveEvent(self, event) -> None:  # noqa: N802
        if self._dropped(event):
            event.acceptProposedAction()
        else:
            event.ignore()

    def dropEvent(self, event) -> None:  # noqa: N802
        path = self._dropped(event)
        if not path:
            event.ignore()
            return
        self.drop_file(path)
        event.acceptProposedAction()

    def drop_file(self, path: str) -> None:
        """An ELF names the snapshot's code, an SVD describes the peripherals, a JSON file is a snapshot."""
        lower = path.lower()
        if lower.endswith(ELF_SUFFIXES):
            self.set_elf(path)
        elif lower.endswith(SVD_SUFFIXES):
            self.show_part("peripherals")
            self.load_svd({"source": "file", "path": path})
        else:
            self.open_snapshot(path)

    # --- settings --------------------------------------------------------------------------------

    def config_data(self) -> dict:
        """What a project file keeps: the ELF, the SVD and the snapshot options."""
        return {
            "elf": self.elf_path(),
            "svd": dict(self._svd_source) if self._svd_source else None,
            "keep_halted": self.keep_halted.isChecked(),
            "stack_bytes": int(self.stack_combo.currentData() or DEFAULT_STACK),
        }

    def apply_config(self, data) -> None:
        if not isinstance(data, dict):
            return
        if isinstance(data.get("keep_halted"), bool):
            self.keep_halted.setChecked(data["keep_halted"])
        stack = data.get("stack_bytes")
        index = (
            self.stack_combo.findData(stack) if isinstance(stack, int) and not isinstance(stack, bool) else -1
        )
        self.stack_combo.setCurrentIndex(index if index >= 0 else self.stack_combo.findData(DEFAULT_STACK))
        path = data.get("elf")
        if isinstance(path, str):
            path = native_path(path)
            if path != self.elf_path() or (path and self.elf is None and self._elf_note != "loading"):
                self.set_elf(path)
        svd = data.get("svd")
        if (
            isinstance(svd, dict)
            and svd.get("source") == "file"
            and isinstance(svd.get("path"), str)
            and svd["path"]
        ):
            source = {"source": "file", "path": native_path(svd["path"])}
        elif (
            isinstance(svd, dict)
            and svd.get("source") == "pyocd"
            and isinstance(svd.get("name"), str)
            and svd["name"]
        ):
            source = {"source": "pyocd", "name": svd["name"]}
        else:
            source = None
        if source is not None and source != self._svd_source:
            self.load_svd(source)

    def view_data(self) -> dict:
        return {
            "part": self.current_part(),
            "panel": self._panel_wanted,
            "basis": self.basis_button.isChecked(),
            # "" for the default folder, relative inside the tool folder: it follows when the tool moves.
            "snapshot_dir": saved_dir(self._snapshot_dir, default_snapshot_dir()),
            "peripheral": self._peripheral,
        }

    def apply_view(self, data) -> None:
        if not isinstance(data, dict):
            return
        if data.get("part") in PARTS:
            self.show_part(data["part"])
        if isinstance(data.get("panel"), bool):
            self._panel_wanted = data["panel"]
            self._show_panel(self._panel_wanted and not self._narrow)
        if isinstance(data.get("basis"), bool):
            self.basis_button.setChecked(data["basis"])
        folder = data.get("snapshot_dir")
        if isinstance(folder, str):
            self.set_snapshot_dir(folder_from(folder, default_snapshot_dir()))
        peripheral = data.get("peripheral")
        if isinstance(peripheral, str) and peripheral:
            if self.svd is not None and any(entry["name"] == peripheral for entry in self._peripherals):
                self.select_peripheral(peripheral)
            else:
                self._peripheral_wanted = peripheral


def clear(layout) -> None:
    """Remove and delete everything in ``layout``, nested layouts included."""
    while layout.count():
        item = layout.takeAt(0)
        widget = item.widget()
        if widget is not None:
            widget.setParent(None)
            widget.deleteLater()
        elif item.layout() is not None:
            clear(item.layout())
