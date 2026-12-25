"""The connection bar, the firmware, memory, erase and device pages, and the confirmation dialog.

Pages collect input and show results. They never talk to the worker: MainWindow decides what
runs, and in which order (for example connecting first when a page asks to read).
"""

from __future__ import annotations

from datetime import datetime
from pathlib import Path

from PySide6.QtCore import QSize, Qt, Signal
from PySide6.QtGui import QBrush, QColor, QIcon
from PySide6.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QCheckBox,
    QComboBox,
    QCompleter,
    QDialog,
    QFileDialog,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMenu,
    QPlainTextEdit,
    QProgressBar,
    QScrollArea,
    QSizePolicy,
    QStackedWidget,
    QTableView,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from daplink_tools.backends.openocd_process import bundled
from daplink_tools.core.images import MAX_IMAGES, overlap_message
from daplink_tools.core.models import ConnectionConfig, ToolError, address_range, hex_bytes, number
from daplink_tools.core.partitions import PARTITION_FILE, ROLE_NAMES, SEARCH_DEPTH
from daplink_tools.core.probes import BACKENDS, DEFAULT_PROBE_TYPE, type_name
from daplink_tools.core.recovery import RECOVER_CONFIRMATION

from . import icons, theme
from .debug_panel import GdbCard, OpenOcdConsole
from .flow_panel import FlowPanel
from .probe_model import (
    Discovery,
    Identity,
    Probe,
    connect_request,
    identity_of,
    identity_text,
    parse_discovery,
    refusal,
    unavailable_reason,
)
from .widgets import (
    AutoStack,
    Banner,
    Dot,
    ElidedLabel,
    EmptyState,
    FileDropEdit,
    HexTableModel,
    LinkPill,
    MemoryMapBar,
    Pill,
    Popover,
    Segmented,
    button,
    card,
    centered_column,
    combo,
    divider,
    hex_address,
    human_size,
    image_color,
    label,
    line_edit,
    mono_font,
    native_path,
    partition_color,
    range_text,
    set_prop,
    split_by_partitions,
    swatch,
    union_size,
)

FIRMWARE_SUFFIXES = (".hex", ".bin", ".elf", ".axf", ".out")
FIRMWARE_FILTER = "固件文件 (*.hex *.bin *.elf *.axf *.out);;所有文件 (*)"
INFERRED_PARTITIONS = "引导程序和应用按镜像里的 MCUboot 镜像头推断。"
ADD_PARTITIONS = f"把构建目录里的 {PARTITION_FILE} 和固件放在一起，可以显示完整的分区，包括升级槽和存储区。"

FREQUENCIES = [
    ("100 kHz", 100_000),
    ("500 kHz", 500_000),
    ("1 MHz", 1_000_000),
    ("2 MHz", 2_000_000),
    ("4 MHz", 4_000_000),
    ("5 MHz", 5_000_000),
    ("8 MHz", 8_000_000),
    ("10 MHz", 10_000_000),
    ("16 MHz", 16_000_000),
    ("20 MHz", 20_000_000),
]
CONNECT_MODES = [
    ("附加（不打断运行）", "attach"),
    ("连接并暂停", "halt"),
    ("复位期间连接", "under-reset"),
    ("先复位再连接", "pre-reset"),
]
RESET_TYPES = [
    ("目标默认", "default"),
    ("硬件复位（nRESET 引脚）", "hardware"),
    ("系统复位", "system"),
    ("内核复位", "core"),
]
BACKEND_CHOICES = [("pyOCD（推荐）", "pyocd"), ("OpenOCD", "openocd")]
OPENOCD_INTERFACE = "interface/cmsis-dap.cfg"
OPENOCD_MAX_COMMANDS = 32
STATES = {
    "RUNNING": ("运行中", "success"),
    "HALTED": ("已暂停", "accent"),
    "RESET": ("复位中", "warning"),
    "SLEEPING": ("睡眠", "accent"),
    "LOCKUP": ("锁死", "danger"),
}
NO_PROBE_HINT = "请检查探针的 USB 连接；如果探针正被 Keil、IDE 等调试软件占用，先关闭它们。"
WARNING_TITLES = {"TARGET_MISMATCH": "备份来自其它目标"}


# --- small helpers ----------------------------------------------------------------------------


def script_path(value: str) -> bool:
    """A path inside OpenOCD's script folder, the only kind a project file may carry."""
    if not value or "\x00" in value:
        return False
    parts = value.replace("\\", "/").split("/")
    return (
        not Path(value).is_absolute() and ":" not in value and not value.startswith("/") and ".." not in parts
    )


def state_label(state: str) -> tuple[str, str]:
    """Readable text and a pill level for a pyOCD core state."""
    return STATES.get(str(state).upper(), (str(state) or "未知", "warning"))


def frequency_text(value: int) -> str:
    for text, hz in FREQUENCIES:
        if hz == value:
            return text
    return f"{value / 1_000_000:g} MHz" if value >= 1_000_000 else f"{value / 1000:g} kHz"


def option_text(options: list[tuple[str, str]], value) -> str:
    return next((text for text, data in options if data == value), str(value or "—"))


def short_id(value: str) -> str:
    return value if len(value) <= 14 else f"{value[:6]}…{value[-6:]}"


def created_text(value: str, seconds: bool = False) -> str:
    """An ISO 8601 time from a file, as the time written there; anything else unchanged."""
    try:
        moment = datetime.fromisoformat(str(value))
    except ValueError:
        return str(value or "—")
    return f"{moment:%Y-%m-%d %H:%M:%S}" if seconds else f"{moment:%Y-%m-%d %H:%M}"


def fingerprint(summary: dict | None) -> str:
    """What was flashed, to recognise it again: the file hash, or for several images each one's hash
    and BIN address."""
    if not summary:
        return ""
    if summary.get("sha256"):
        return summary["sha256"]
    return "+".join(
        f"{image['sha256']}@{image.get('base_address', '')}" for image in summary.get("images", [])
    )


def when(timestamp: datetime) -> str:
    return (
        f"{timestamp:%H:%M:%S}" if timestamp.date() == datetime.now().date() else f"{timestamp:%m-%d %H:%M}"
    )


def watch_number(edit: QLineEdit, name: str) -> None:
    """Outline the field in red while its text is not a valid number."""

    def check(text: str) -> None:
        try:
            number(text, name)
        except ToolError as exc:
            set_prop(edit, "invalid", True)
            edit.setToolTip(str(exc))
        else:
            set_prop(edit, "invalid", False)
            edit.setToolTip("")

    edit.textChanged.connect(check)


def flat_table(headers: list[str]) -> QTableWidget:
    table = QTableWidget(0, len(headers))
    table.setProperty("flat", True)
    table.setHorizontalHeaderLabels(headers)
    table.verticalHeader().hide()
    table.verticalHeader().setDefaultSectionSize(30)
    table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
    table.setSelectionMode(QAbstractItemView.SelectionMode.NoSelection)
    table.setFocusPolicy(Qt.FocusPolicy.NoFocus)
    table.setShowGrid(False)
    table.setWordWrap(False)
    table.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
    header = table.horizontalHeader()
    header.setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
    header.setDefaultAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
    header.setHighlightSections(False)
    return table


def fill_table(
    table: QTableWidget, rows: list[list[str]], mono: set[int] = frozenset(), max_rows: int = 8
) -> None:
    table.setRowCount(len(rows))
    font = mono_font(12)
    for row, values in enumerate(rows):
        for column, value in enumerate(values):
            item = QTableWidgetItem(value)
            if column in mono:
                item.setFont(font)
            table.setItem(row, column, item)
    visible = max(1, min(len(rows), max_rows))
    header = table.horizontalHeader().sizeHint().height()
    table.setFixedHeight(header + visible * table.verticalHeader().defaultSectionSize() + 4)


def region_at(regions: list[dict], address: int) -> dict | None:
    return next((r for r in regions if r["start"] <= address < r["start"] + r["length"]), None)


def hash_text(value: str | None) -> str:
    """A SHA256 in two halves, so it fits a dialog without being cut off."""
    value = value or "—"
    return f"{value[:32]}\n{value[32:]}" if len(value) > 32 else value


DATA_FORMAT_NAMES = {"ihex": "HEX", "bin": "BIN"}  # How backups keep their bytes.


def segment_hashes(segments: list[dict], limit: int = 8) -> str:
    """Each segment's start and hash, for data split over several files."""
    lines = [f"0x{item['address']:08X}  {item['sha256'][:16]}…" for item in segments[:limit]]
    if len(segments) > limit:
        lines.append(f"… 另有 {len(segments) - limit} 段")
    return "\n".join(lines)


def ranges_text(ranges: list[dict], limit: int = 8) -> str:
    lines = [f"{range_text(r['address'], r['length'])}   {human_size(r['length'])}" for r in ranges[:limit]]
    if len(ranges) > limit:
        lines.append(f"… 另有 {len(ranges) - limit} 段")
    return "\n".join(lines)


# --- page frame -------------------------------------------------------------------------------


class Page(QWidget):
    """A titled page that scrolls when the window is small and centres on wide screens."""

    def __init__(self, title: str, subtitle: str, parent=None, max_width: int = 1120):
        super().__init__(parent)
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)
        self.scroll = QScrollArea()
        self.scroll.setWidgetResizable(True)
        self.scroll.setFrameShape(QFrame.Shape.NoFrame)
        host = QWidget()
        host.setObjectName("scrollBody")
        self.body = centered_column(host, max_width=max_width)
        self.header_bar = QWidget()  # A page may put its own state in this row, or hide it.
        self.header = QHBoxLayout(self.header_bar)
        self.header.setContentsMargins(0, 0, 0, 0)
        self.header.setSpacing(12)
        heading = QHBoxLayout()  # The first item of the header row, which pages extend by index.
        heading.setSpacing(12)
        self.badge = QLabel()
        self.badge.setObjectName("pageBadge")
        self.badge.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.badge.hide()
        heading.addWidget(self.badge, 0, Qt.AlignmentFlag.AlignVCenter)
        titles = QVBoxLayout()
        titles.setSpacing(2)
        self.title = label(title, "heading")
        self.subtitle = label(subtitle, "muted", wrap=True)
        titles.addWidget(self.title)
        titles.addWidget(self.subtitle)
        heading.addLayout(titles, 1)
        self.header.addLayout(heading, 1)
        self.header_actions = QHBoxLayout()
        self.header_actions.setSpacing(8)
        self.header.addLayout(self.header_actions)
        self.body.addWidget(self.header_bar)
        self.banner = Banner()
        self.body.addWidget(self.banner)
        self.scroll.setWidget(host)
        outer.addWidget(self.scroll, 1)

    def set_badge(self, glyph: str, section: str) -> None:
        """The page's icon by its title, in the page's hue (theme.SECTIONS); smaller beside a one-line
        title."""
        compact = self.subtitle.isHidden()
        self.badge.setFixedSize(*((30, 30) if compact else (40, 40)))
        self.badge.setProperty("section", section)
        icons.bind(self.badge, glyph, f"section:{section}", size=16 if compact else 20)
        self.badge.show()

    def show_banner(self, level: str, title: str, body: str = "", action=None) -> None:
        self.banner.show_message(level, title, body, action)
        self.scroll.ensureWidgetVisible(self.banner)

    def clear_banner(self) -> None:
        self.banner.clear()


# --- connection bar ---------------------------------------------------------------------------


class ConnectionBar(QFrame):
    """Probe, target and clock, always visible; rarely changed settings live in a popover."""

    refresh_requested = Signal()
    connect_requested = Signal()
    disconnect_requested = Signal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("header")
        self.setFixedHeight(58)
        self._discovery = Discovery()
        # The probe to use: chosen in the list or loaded from settings. It stays wanted while
        # discovery does not offer it; no other probe is ever substituted.
        self._wanted: Identity | None = None
        self._connected = False
        layout = QHBoxLayout(self)
        layout.setContentsMargins(20, 0, 12, 0)
        layout.setSpacing(8)

        self.probe = combo(elide=True)  # Type, serial and description; the whole entry is in the tooltip.
        self.probe.setMinimumContentsLength(12)
        self.probe.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.probe.setMaximumWidth(420)
        self.probe.setPlaceholderText("未发现探针")
        self.probe.currentIndexChanged.connect(self._probe_selected)
        self.refresh_button = button(
            callback=self.refresh_requested.emit, icon_name="refresh", variant="ghost", tooltip="重新查找探针"
        )
        self.target = combo(editable=True)
        self.target.setMinimumContentsLength(10)
        self.target.setMaximumWidth(200)
        self.target.setInsertPolicy(QComboBox.InsertPolicy.NoInsert)
        self.target.addItems(["nrf54l", "cortex_m"])
        self.target.setCurrentText("nrf54l")
        self.target.setToolTip("pyOCD 目标类型，输入可筛选，例如 nrf54l")
        completer = self.target.completer()
        completer.setFilterMode(Qt.MatchFlag.MatchContains)
        completer.setCaseSensitivity(Qt.CaseSensitivity.CaseInsensitive)
        completer.setCompletionMode(QCompleter.CompletionMode.PopupCompletion)
        self.frequency = combo()
        self.frequency.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToContents)
        for text, value in FREQUENCIES:
            self.frequency.addItem(text, value)
        self.frequency.setCurrentIndex(self.frequency.findData(10_000_000))
        self.frequency.setToolTip("SWD 时钟。连接不稳定或线较长时，降低时钟再试")
        self.settings_button = button(
            callback=self._show_settings,
            icon_name="settings",
            variant="ghost",
            tooltip="连接设置：后端、连接模式、复位方式、CMSIS-Pack",
        )
        self.backend_pill = LinkPill("OpenOCD", "accent")
        self.backend_pill.setToolTip("通过 OpenOCD 连接；点击打开连接设置")
        self.backend_pill.clicked.connect(self._show_settings)
        self.backend_pill.hide()

        layout.addWidget(label("探针", "field"))
        layout.addWidget(self.probe, 1)
        layout.addWidget(self.refresh_button)
        layout.addSpacing(10)
        layout.addWidget(label("目标", "field"))
        layout.addWidget(self.target)
        layout.addSpacing(10)
        layout.addWidget(label("时钟", "field"))
        layout.addWidget(self.frequency)
        layout.addWidget(self.backend_pill)
        layout.addWidget(self.settings_button)
        layout.addStretch(0)
        self.state_box = QFrame()  # A soft pill in the state's colour.
        self.state_box.setObjectName("connState")
        self.state_box.setProperty("level", "neutral")
        self.state_box.setFixedHeight(28)
        state = QHBoxLayout(self.state_box)
        state.setContentsMargins(10, 0, 12, 0)
        state.setSpacing(8)
        self.dot = Dot()
        self.state = ElidedLabel("未连接", "secondary", Qt.TextElideMode.ElideRight)
        self.state.setMaximumWidth(240)
        state.addWidget(self.dot)
        state.addWidget(self.state)
        layout.addWidget(self.state_box)
        layout.addSpacing(6)
        self.connect_button = button("连接", self._toggle_connection, icon_name="plug")
        self.connect_button.setMinimumWidth(84)
        layout.addWidget(self.connect_button)
        self.more_button = button(icon_name="more", variant="ghost", tooltip="更多")
        self.more_menu = QMenu(self.more_button)
        self.more_button.setMenu(self.more_menu)
        layout.addWidget(self.more_button)

        self.popover = Popover(self)
        self.popover.setMinimumWidth(400)
        self.popover.body.addWidget(label("连接设置", "title"))
        grid = QGridLayout()
        grid.setHorizontalSpacing(12)
        grid.setVerticalSpacing(10)
        self.backend = combo()
        for text, value in BACKEND_CHOICES:
            self.backend.addItem(text, value)
        self.backend.setToolTip("执行烧录、读写和调试的后端。OpenOCD 只支持 CMSIS-DAP 探针")
        self.backend.currentIndexChanged.connect(lambda _: self._backend_changed())
        self.mode = combo()
        for text, value in CONNECT_MODES:
            self.mode.addItem(text, value)
        self.reset = combo()
        for text, value in RESET_TYPES:
            self.reset.addItem(text, value)
        self.pack = line_edit(placeholder="内置目标无需填写")
        self.pack_browse = button("选择…", self._choose_pack)
        grid.addWidget(label("后端", "field"), 0, 0)
        grid.addWidget(self.backend, 0, 1, 1, 2)
        grid.addWidget(label("连接模式", "field"), 1, 0)
        grid.addWidget(self.mode, 1, 1, 1, 2)
        grid.addWidget(label("复位方式", "field"), 2, 0)
        grid.addWidget(self.reset, 2, 1, 1, 2)
        grid.addWidget(label("CMSIS-Pack", "field"), 3, 0)
        grid.addWidget(self.pack, 3, 1)
        grid.addWidget(self.pack_browse, 3, 2)
        grid.setColumnStretch(1, 1)
        self.popover.body.addLayout(grid)
        self._build_openocd()
        self.popover_note = label("", "muted", wrap=True)
        self.popover.body.addWidget(self.popover_note)
        self._inputs = [
            self.probe,
            self.refresh_button,
            self.target,
            self.frequency,
            self.backend,
            self.mode,
            self.reset,
            self.pack,
            self.pack_browse,
            self.openocd_executable,
            self.openocd_browse,
            self.openocd_interface,
            self.openocd_target,
            self.openocd_commands,
        ]
        self._inputs_enabled = True
        self._backend_changed()

    def _build_openocd(self) -> None:
        """OpenOCD's program and configuration files (docs/debug-api.md#连接参数), shown when it is chosen."""
        self.openocd_box = QFrame()
        box = QVBoxLayout(self.openocd_box)
        box.setContentsMargins(0, 0, 0, 0)
        box.setSpacing(10)
        box.addWidget(divider())
        grid = QGridLayout()
        grid.setHorizontalSpacing(12)
        grid.setVerticalSpacing(10)
        self.openocd_executable = line_edit(placeholder="自动查找 openocd.exe")
        self.openocd_executable.setToolTip("留空时在 PATH 和常见安装位置中查找；只保存在本机设置中")
        self.openocd_executable.editingFinished.connect(self._executable_edited)
        self.openocd_browse = button("选择…", self._choose_openocd)
        self.openocd_interface = line_edit(OPENOCD_INTERFACE, mono=True)
        self.openocd_interface.setToolTip(
            "脚本目录下的相对路径，或本机的绝对路径；DAPLink 使用 CMSIS-DAP 接口"
        )
        self.openocd_target = line_edit(mono=True, placeholder="按目标自动选择，如 target/nordic/nrf54l.cfg")
        self.openocd_target.setToolTip("留空时按目标查表；查不到时必须填写")
        self.openocd_commands = QPlainTextEdit()
        self.openocd_commands.setFont(mono_font())
        self.openocd_commands.setPlaceholderText("init 之前执行的配置命令，每行一条（可不填）")
        self.openocd_commands.setFixedHeight(64)
        self.openocd_commands.setToolTip(
            f"最多 {OPENOCD_MAX_COMMANDS} 条，每条最多 512 字符；只保存在本机设置中"
        )
        grid.addWidget(label("程序", "field"), 0, 0)
        grid.addWidget(self.openocd_executable, 0, 1)
        grid.addWidget(self.openocd_browse, 0, 2)
        grid.addWidget(label("接口配置", "field"), 1, 0)
        grid.addWidget(self.openocd_interface, 1, 1, 1, 2)
        grid.addWidget(label("目标配置", "field"), 2, 0)
        grid.addWidget(self.openocd_target, 2, 1, 1, 2)
        grid.addWidget(label("额外命令", "field"), 3, 0, Qt.AlignmentFlag.AlignTop)
        grid.addWidget(self.openocd_commands, 3, 1, 1, 2)
        grid.setColumnStretch(1, 1)
        box.addLayout(grid)
        self.openocd_status = label("", "secondary", wrap=True)
        self.openocd_status.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        box.addWidget(self.openocd_status)
        self.popover.body.addWidget(self.openocd_box)
        self._executable_seen = ""

    @property
    def openocd_chosen(self) -> bool:
        return self.backend.currentData() == "openocd"

    def _backend_changed(self) -> None:
        chosen = self.openocd_chosen
        self.openocd_box.setVisible(chosen)
        self.backend_pill.setVisible(chosen)
        self._sync_pack()
        self._update_openocd_status()
        self._update_note()
        self._sync_probe_tip()
        if self.popover.isVisible():
            self.popover.adjustSize()

    def _executable_edited(self) -> None:
        text = self.openocd_executable.text().strip()
        if text != self._executable_seen:
            self._executable_seen = text
            self.refresh_requested.emit()  # Discovery checks this program and reports its version.

    def _choose_openocd(self) -> None:
        path, _ = QFileDialog.getOpenFileName(
            self,
            "选择 OpenOCD 程序",
            self.openocd_executable.text(),
            "OpenOCD (openocd.exe openocd);;所有文件 (*)",
        )
        if path:
            self.openocd_executable.setText(native_path(path))
            self._executable_edited()

    def _update_openocd_status(self) -> None:
        driver = self._discovery.openocd
        if driver is None:
            text, role = "刷新探针列表后显示检测到的 OpenOCD。", "secondary"
        elif driver.available:
            where = (
                "模拟进程，不访问硬件"
                if driver.simulated
                else "随工具提供"
                if bundled(driver.executable)
                else driver.executable
            )
            text, role = f"已找到 OpenOCD {driver.version}：{where}", "success"
        elif driver.state == "missing_dependency":
            text, role = (
                "未找到 OpenOCD 程序。请安装 OpenOCD 0.12.0 或更新的版本，或在上面指定 openocd.exe 的位置。",
                "danger",
            )
        else:
            text, role = driver.text(), "danger"
        self.openocd_status.setText(text)
        set_prop(self.openocd_status, "role", role)

    def _show_settings(self) -> None:
        self._update_note()
        self.popover.show_below(self.settings_button)

    def _update_note(self) -> None:
        if self._connected:
            text = "已连接：断开后才能修改连接设置。"
        elif self.openocd_chosen:
            text = (
                "OpenOCD 后端只支持 CMSIS-DAP 探针；连接模式为附加或暂停，复位方式为目标默认或系统复位，"
                "不使用 CMSIS-Pack。目标配置没有 flash bank 时不能烧录和擦除。"
                "程序位置、绝对路径的配置文件和额外命令只保存在本机，不写入项目配置。"
            )
        else:
            text = (
                "附加模式不打断正在运行的程序；烧录、写入和擦除前会自动暂停目标。"
                "连接失败时不会自动整片擦除解锁。"
            )
        self.popover_note.setText(text)

    def _choose_pack(self) -> None:
        path, _ = QFileDialog.getOpenFileName(
            self, "选择 CMSIS-Pack", self.pack.text(), "CMSIS-Pack (*.pack)"
        )
        if path:
            self.pack.setText(native_path(path))

    def _toggle_connection(self) -> None:
        (self.disconnect_requested if self._connected else self.connect_requested).emit()

    def _probe_selected(self, index: int) -> None:
        probe = self._discovery.by_key(self.probe.itemData(index)) if index >= 0 else None
        if probe is not None:
            self._wanted = probe.identity
        self._sync_probe_tip()

    def _sync_probe_tip(self) -> None:
        index = self.probe.currentIndex()
        if index >= 0:
            tip = self.probe.itemData(index, Qt.ItemDataRole.ToolTipRole) or ""
        elif missing := self.missing_probe_id():
            reason = self.missing_reason()
            tip = f"指定的探针未找到：{missing}" + (f"\n{reason}" if reason else "")
        else:
            tip = ""
        notes = self.driver_notes()
        backend = "通过 OpenOCD 连接" if self.openocd_chosen else ""
        self.probe.setToolTip("\n".join(part for part in (tip, backend, notes) if part))

    def selected_probe(self) -> Probe | None:
        return self._discovery.by_key(self.probe.currentData())

    def probe_count(self) -> int:
        return len(self._discovery.probes)

    def missing_probe_id(self) -> str:
        """The remembered probe, such as "J-Link 801000001", while discovery does not offer it.

        A remembered selection stays explicit; no different physical probe is ever substituted.
        """
        if self._wanted is None or self._discovery.find(self._wanted) is not None:
            return ""
        return identity_text(self._wanted)

    def missing_reason(self) -> str:
        """Why the remembered probe cannot be offered, when it is more than "not plugged in"."""
        return unavailable_reason(self._wanted, self._discovery) if self.missing_probe_id() else ""

    def driver_notes(self) -> str:
        """Drivers that do not work, one per line; a missing J-Link library is normal without one."""
        return "\n".join(driver.text() for driver in self._discovery.problems())

    def refused(self) -> str:
        """Why no probe can be connected although some were found: the selected one, or every one, is
        refused by discovery (such as two probes of one type with one serial number). Empty otherwise.
        """
        probe = self.selected_probe()
        if probe is not None:
            return "" if probe.connectable else refusal(probe)
        probes = self._discovery.probes
        if self.missing_probe_id() or any(probe.connectable for probe in probes):
            return ""
        return "\n".join(refusal(probe) for probe in probes)

    def _placeholder(self) -> str:
        """What the empty probe list says: nothing selected, and why."""
        if self.missing_probe_id():
            return "指定探针未连接"
        if self._discovery.probes:  # Found, but each one is refused, such as two with one serial number.
            return "没有可连接的探针"
        return "未发现探针"

    def set_discovery(self, data) -> None:
        """Typed discovery, or the older CMSIS-DAP list (see probe_model)."""
        discovery = data if isinstance(data, Discovery) else parse_discovery(data)
        self._discovery = discovery
        self.probe.blockSignals(True)
        self.probe.clear()
        model = self.probe.model()
        for probe in discovery.probes:
            text = f"{probe.type_name} · {short_id(probe.serial)} · {probe.description}"
            tip = [probe.description, f"类型：{probe.type_name}", f"序列号：{probe.serial}"]
            if probe.vendor:
                tip.insert(1, f"厂商：{probe.vendor}")
            if probe.simulated:
                tip.append("模拟探针，不访问硬件")
            if probe.held_by == "openocd":
                tip.append("本工具的 OpenOCD 正在使用它")
            if not probe.connectable:
                text += " · 不能连接"
                tip.append(probe.message or "当前不能连接")
            self.probe.addItem(text, probe.key)
            self.probe.setItemData(self.probe.count() - 1, "\n".join(tip), Qt.ItemDataRole.ToolTipRole)
            if not probe.connectable:
                model.item(self.probe.count() - 1).setEnabled(False)
        problems = discovery.problems()
        if problems and discovery.probes:
            self.probe.insertSeparator(self.probe.count())
        for driver in problems:  # Shown where the operator looks for the probe; never selectable.
            self.probe.addItem(icons.icon("alert", theme.current().warning), driver.text(), None)
            self.probe.setItemData(self.probe.count() - 1, driver.text(), Qt.ItemDataRole.ToolTipRole)
            model.item(self.probe.count() - 1).setEnabled(False)
        current = discovery.find(self._wanted)
        if current is None and self._wanted is None:
            # A first-time user starts with the first probe that can connect. A remembered or chosen
            # probe stays missing until it returns or the operator chooses another.
            current = next((probe for probe in discovery.probes if probe.connectable), None)
        self.probe.setCurrentIndex(self.probe.findData(current.key) if current else -1)
        self.probe.blockSignals(False)
        if current is not None and self._wanted is None:
            self._wanted = current.identity
        self.probe.setPlaceholderText(self._placeholder())
        self._sync_probe_tip()
        self._update_openocd_status()
        if discovery.targets:
            text = self.target.currentText()
            self.target.blockSignals(True)
            self.target.clear()
            self.target.addItems(list(discovery.targets))
            self.target.setCurrentText(text)
            self.target.blockSignals(False)

    def raw_config(self) -> dict:
        """As typed, for settings and project profiles: the probe as its separate identity fields.

        Of OpenOCD's settings only script-relative configuration files go here: a project file never
        names a program to start or commands to run (``local_openocd`` keeps those on this computer).
        """
        probe = self.selected_probe()
        backend, probe_type, probe_id = (
            probe.identity if probe else self._wanted or (self.backend.currentData(), DEFAULT_PROBE_TYPE, "")
        )
        if backend in BACKENDS:  # An unsupported one stays as saved, so the bar can say so.
            backend = self.backend.currentData()
        return {
            "backend": backend,
            "probe_type": probe_type,
            "probe_id": probe_id,
            "target": self.target.currentText().strip(),
            "frequency": self.frequency.currentData(),
            "connect_mode": self.mode.currentData(),
            "reset_type": self.reset.currentData(),
            "pack": self.pack.text().strip(),
            "openocd": {
                key: value
                for key, value in (
                    ("interface", self.openocd_interface.text().strip()),
                    ("target_config", self.openocd_target.text().strip()),
                )
                if script_path(value)
            },
        }

    def local_openocd(self) -> dict:
        """OpenOCD's settings for this computer only (the window's local settings file)."""
        return {
            "executable": self.openocd_executable.text().strip(),
            "interface": self.openocd_interface.text().strip(),
            "target_config": self.openocd_target.text().strip(),
            "commands": self.openocd_commands_list(),
        }

    def apply_local_openocd(self, data) -> None:
        if not isinstance(data, dict):
            return
        for edit, key in (
            (self.openocd_executable, "executable"),
            (self.openocd_interface, "interface"),
            (self.openocd_target, "target_config"),
        ):
            if isinstance(data.get(key), str):
                edit.setText(data[key])
        commands = data.get("commands")
        if isinstance(commands, list):
            self.openocd_commands.setPlainText("\n".join(item for item in commands if isinstance(item, str)))
        self._executable_seen = self.openocd_executable.text().strip()

    def openocd_commands_list(self) -> list[str]:
        lines = (line.strip() for line in self.openocd_commands.toPlainText().splitlines())
        return [line for line in lines if line]

    def openocd_request(self) -> dict:
        """The ``openocd`` object of a connect request; empty fields mean the worker's defaults."""
        request: dict = {"interface": self.openocd_interface.text().strip() or OPENOCD_INTERFACE}
        if executable := self.openocd_executable.text().strip():
            request["executable"] = executable
        if target := self.openocd_target.text().strip():
            request["target_config"] = target
        if commands := self.openocd_commands_list():
            request["commands"] = commands
        return request

    def discover_params(self) -> dict:
        """Discovery checks the OpenOCD program named here, or looks for one."""
        executable = self.openocd_executable.text().strip()
        return {"openocd": {"executable": executable}} if executable else {}

    def connect_params(self) -> dict:
        """The connect request for the selected probe, in the form the running worker understands."""
        if missing := self.missing_probe_id():
            reason = self.missing_reason()
            raise ToolError(
                f"未找到指定的探针：{missing}。{reason + chr(10) if reason else ''}"
                "已停止自动连接，未执行烧录、写入或擦除。"
                "请重新连接该探针并刷新，或在探针列表中手动选择其它设备。"
            )
        probe = self.selected_probe()
        if probe is None:
            raise ToolError(self.refused() or "请先刷新并选择探针")
        request = connect_request(probe, self.raw_config(), self._discovery)
        if request.get("backend") == "openocd":
            request["openocd"] = self.openocd_request()
            if len(request["openocd"].get("commands", [])) > OPENOCD_MAX_COMMANDS:
                raise ToolError(f"OpenOCD 额外命令最多 {OPENOCD_MAX_COMMANDS} 条")
        ConnectionConfig.from_dict(request)  # The same checks the worker makes, before anything runs.
        return request

    def config(self) -> ConnectionConfig:
        return ConnectionConfig.from_dict(self.connect_params())

    def apply_config(self, data: dict) -> None:
        self.target.setCurrentText(str(data.get("target") or "nrf54l"))
        frequency = data.get("frequency")
        if (
            isinstance(frequency, int)
            and not isinstance(frequency, bool)
            and 1_000 <= frequency <= 50_000_000
            and self.frequency.findData(frequency) < 0
        ):
            self.frequency.addItem(frequency_text(frequency), frequency)
        for box, key in (
            (self.frequency, "frequency"),
            (self.mode, "connect_mode"),
            (self.reset, "reset_type"),
        ):
            index = box.findData(data.get(key))
            if index >= 0:
                box.setCurrentIndex(index)
        self.pack.setText(str(data.get("pack") or ""))
        backend = data.get("backend")
        index = self.backend.findData(backend if backend in BACKENDS else "pyocd")
        self.backend.setCurrentIndex(index)
        openocd = data.get("openocd") if isinstance(data.get("openocd"), dict) else {}
        for edit, key in ((self.openocd_interface, "interface"), (self.openocd_target, "target_config")):
            value = openocd.get(key)
            if isinstance(value, str) and script_path(value):  # Never a program or an absolute path.
                edit.setText(value)
        wanted = identity_of(data)  # Saved before probe types existed: a CMSIS-DAP.
        if wanted:
            self._wanted = wanted
            probe = self._discovery.find(wanted)
            self.probe.setCurrentIndex(self.probe.findData(probe.key) if probe else -1)
            self.probe.setPlaceholderText(self._placeholder())
            self._sync_probe_tip()

    def set_inputs_enabled(self, enabled: bool) -> None:
        self._inputs_enabled = enabled
        for widget in self._inputs:
            widget.setEnabled(enabled)
        self._sync_pack()

    def _sync_pack(self) -> None:
        # OpenOCD takes the target from its own configuration files, never from a CMSIS-Pack.
        chosen = self.openocd_chosen
        for widget in (self.pack, self.pack_browse):
            widget.setEnabled(self._inputs_enabled and not chosen)
        self.pack.setToolTip("OpenOCD 后端不使用 CMSIS-Pack，目标由目标配置决定" if chosen else "")

    def set_state(self, level: str, text: str, connected: bool, tooltip: str = "") -> None:
        self.dot.set_level(level)
        set_prop(self.state_box, "level", level)
        self.state.setText(text)
        self.state.setToolTip(tooltip)
        self._connected = connected
        self.connect_button.setText("断开" if connected else "连接")
        self.connect_button.setToolTip(
            "断开目标，释放探针" if connected else "连接目标（烧录、读写时也会自动连接）"
        )
        self._update_note()


# --- program ----------------------------------------------------------------------------------


class ProgramPage(Page):
    program_requested = Signal()
    verify_requested = Signal()
    cancel_requested = Signal()
    file_chosen = Signal(str)
    files_chosen = Signal(list)  # Several files at once replace the selection.
    images_added = Signal(list)
    image_removed = Signal(int)
    images_cleared = Signal()
    base_changed = Signal()
    recent_cleared = Signal()

    MODES = (
        ("固件烧录", "选择固件后按 F5：自动连接，擦写、烧录并逐字节校验"),
        ("自动验证", "按流程烧录、复位，等待 RTT 或串口中的输出并生成报告；F5 运行当前流程"),
    )

    def __init__(self, parent=None):
        super().__init__(*self.MODES[0], parent)
        self._path = ""
        self._images: list[dict] = []  # {"path", "base"}: base is the BIN address text.
        self._image_rows: list[dict] = []
        self._recent: list[str] = []
        self._summary: dict | None = None
        self._regions: list[dict] = []
        self.views = AutoStack()
        self.views.addWidget(self._build_empty())
        self.views.addWidget(self._build_file())
        self.body.addWidget(self.views)
        from daplink_tools.paths import default_report_dir

        # Automatic verification shares the page: every flow starts from the images chosen here.
        self.flows = FlowPanel(self._flow_images, str(default_report_dir()))
        self.flows.hide()
        self.body.addWidget(self.flows)
        self.body.addStretch(1)
        self.mode_switch = Segmented(["烧录", "自动验证"])
        self.mode_switch.setToolTip("烧录固件，或按流程烧录并检查运行输出")
        self.mode_switch.changed.connect(self.set_mode)
        self.header_actions.addWidget(self.mode_switch)
        self.footer = QWidget()
        centered_column(self.footer, (28, 0, 28, 18)).addWidget(self._build_actions())
        self.layout().addWidget(self.footer)
        self.set_path("")

    @property
    def mode(self) -> int:
        return self.mode_switch.currentIndex()

    def set_mode(self, index) -> None:
        """0: flash the chosen images; 1: automatic verification."""
        index = 1 if index == 1 else 0
        self.mode_switch.setCurrentIndex(index)
        self.views.setVisible(index == 0)
        self.footer.setVisible(index == 0)
        self.flows.setVisible(index == 1)
        self.title.setText(self.MODES[index][0])
        self.subtitle.setText(self.MODES[index][1])

    def _flow_images(self) -> list[dict]:
        """The images a flow's "使用烧录页的镜像" stands for; ToolError when a BIN has no address."""
        return self.image_specs() if self._path else []

    # building

    def _build_empty(self) -> QWidget:
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(16)
        self.drop_zone = QFrame()
        self.drop_zone.setObjectName("dropZone")
        zone = QVBoxLayout(self.drop_zone)
        zone.setContentsMargins(24, 36, 24, 36)
        zone.setSpacing(10)
        badge = QLabel()
        badge.setObjectName("dropBadge")
        badge.setFixedSize(56, 56)
        badge.setAlignment(Qt.AlignmentFlag.AlignCenter)
        icons.bind(badge, "upload", "accent_text", size=26)
        zone.addWidget(badge, 0, Qt.AlignmentFlag.AlignHCenter)
        title = label("把固件文件拖到这里", "heading")
        title.setAlignment(Qt.AlignmentFlag.AlignCenter)
        zone.addWidget(title)
        note = label("支持 HEX、BIN、ELF、AXF、OUT。文件只会被读取，不会被修改。", "muted", wrap=True)
        note.setAlignment(Qt.AlignmentFlag.AlignCenter)
        zone.addWidget(note)
        zone.addSpacing(6)
        row = QHBoxLayout()
        row.setSpacing(10)
        row.addStretch(1)
        self.choose_button = button("选择文件…", self.choose_file, variant="primary", icon_name="folder")
        row.addWidget(self.choose_button)
        row.addWidget(label("Ctrl+O", "kbd"))
        row.addStretch(1)
        zone.addLayout(row)
        layout.addWidget(self.drop_zone)

        self.recent_card, recent = card("最近使用", margins=(16, 14, 16, 10), spacing=6)
        self.recent_list = QListWidget()
        self.recent_list.setObjectName("recentList")
        self.recent_list.setFrameShape(QFrame.Shape.NoFrame)
        self.recent_list.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.recent_list.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.recent_list.setCursor(Qt.CursorShape.PointingHandCursor)
        self.recent_list.itemClicked.connect(
            lambda item: self.file_chosen.emit(item.data(Qt.ItemDataRole.UserRole))
        )
        recent.addWidget(self.recent_list)
        layout.addWidget(self.recent_card)
        return page

    def _build_file(self) -> QWidget:
        frame, layout = card(margins=(20, 18, 20, 18), spacing=14)
        frame.setObjectName("fileCard")
        self.file_card = frame
        self.heads = AutoStack()
        single = QWidget()
        self.heads.addWidget(single)
        self.heads.addWidget(self._build_image_list())
        layout.addWidget(self.heads)
        layout = QVBoxLayout(single)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(14)
        head = QHBoxLayout()
        head.setSpacing(14)
        self.file_badge = QLabel()
        self.file_badge.setObjectName("fileBadge")
        self.file_badge.setFixedSize(44, 44)
        self.file_badge.setAlignment(Qt.AlignmentFlag.AlignCenter)
        icons.bind(self.file_badge, "file", "accent", size=22)
        head.addWidget(self.file_badge, 0, Qt.AlignmentFlag.AlignTop)
        names = QVBoxLayout()
        names.setSpacing(4)
        title = QHBoxLayout()
        title.setSpacing(8)
        self.file_name = ElidedLabel("", "name")
        self.format_pill = Pill("HEX")
        self.format_pill.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        self.file_state = Pill("", "accent")
        self.file_state.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        self.file_state.hide()
        title.addWidget(self.file_name)
        title.addWidget(self.format_pill)
        title.addWidget(self.file_state)
        title.addStretch(1)
        names.addLayout(title)
        self.file_dir = ElidedLabel("", "muted")
        self.file_dir.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        names.addWidget(self.file_dir)
        head.addLayout(names, 1)
        self.recent_button = button("最近", icon_name="history", variant="ghost", tooltip="最近使用的固件")
        self.recent_menu = QMenu(self.recent_button)
        self.recent_menu.setToolTipsVisible(True)
        self.recent_button.setMenu(self.recent_menu)
        self.change_button = button(
            "更换…", self.choose_file, icon_name="folder", tooltip="选择其他固件（Ctrl+O）；可以一次选择多个"
        )
        self.add_button = button(
            "添加镜像",
            self.add_images,
            icon_name="plus",
            variant="ghost",
            tooltip="再添加镜像，例如 bootloader 和应用，一次烧录全部",
        )
        head.addWidget(self.recent_button, 0, Qt.AlignmentFlag.AlignTop)
        head.addWidget(self.add_button, 0, Qt.AlignmentFlag.AlignTop)
        head.addWidget(self.change_button, 0, Qt.AlignmentFlag.AlignTop)
        layout.addLayout(head)
        layout.addWidget(divider())

        stats = QGridLayout()
        stats.setHorizontalSpacing(36)
        stats.setVerticalSpacing(3)
        self.stat_size = label("—", "stat")
        self.stat_segments = label("—", "stat")
        self.stat_modified = label("—", "stat")
        self.sha = label("—", "statMono")
        self.copy_sha = button(
            callback=self._copy_sha, icon_name="copy", variant="ghost", tooltip="复制完整 SHA256"
        )
        self.copy_sha.setProperty("compact", True)  # Sits on the text line, so no button padding.
        self.copy_sha.setIconSize(QSize(14, 14))
        self.copy_sha.setFixedSize(24, 22)
        sha_row = QHBoxLayout()
        sha_row.setSpacing(4)
        sha_row.addWidget(self.sha)
        sha_row.addWidget(self.copy_sha)
        sha_row.addStretch(1)
        for column, (key, value) in enumerate(
            (("大小", self.stat_size), ("地址段", self.stat_segments), ("修改时间", self.stat_modified))
        ):
            stats.addWidget(label(key, "key"), 0, column)
            stats.addWidget(value, 1, column)
        stats.addWidget(label("SHA256", "key"), 0, 3)
        stats.addLayout(sha_row, 1, 3)
        stats.setColumnStretch(3, 1)
        layout.addLayout(stats)

        self.bin_row = QWidget()
        bin_layout = QHBoxLayout(self.bin_row)
        bin_layout.setContentsMargins(0, 0, 0, 0)
        bin_layout.setSpacing(10)
        bin_layout.addWidget(label("BIN 写入地址", "field"))
        self.base = line_edit("0x00000000", mono=True, width=140)
        watch_number(self.base, "BIN 写入地址")
        self.base.textChanged.connect(lambda _: self.base_changed.emit())
        bin_layout.addWidget(self.base)
        bin_layout.addWidget(
            label("BIN 不含地址信息，从这里开始写入；HEX / ELF 使用文件内的地址", "muted", wrap=True), 1
        )
        layout.addWidget(self.bin_row)
        layout = self.file_card.layout()
        layout.addWidget(divider())

        self.detail = AutoStack()
        self.detail.addWidget(label("正在解析…", "muted"))
        error_page = QWidget()
        error_layout = QVBoxLayout(error_page)
        error_layout.setContentsMargins(0, 0, 0, 0)
        self.image_error = Banner(closable=False)
        error_layout.addWidget(self.image_error)
        self.detail.addWidget(error_page)
        ready = QWidget()
        ready_layout = QVBoxLayout(ready)
        ready_layout.setContentsMargins(0, 0, 0, 0)
        ready_layout.setSpacing(12)
        map_head = QHBoxLayout()
        map_head.addWidget(label("写入位置", "title"))
        map_head.addStretch(1)
        self.map_note = label("", "muted")
        map_head.addWidget(self.map_note)
        ready_layout.addLayout(map_head)
        self.overlap_note = Banner(closable=False)
        ready_layout.addWidget(self.overlap_note)
        self.memory_map = MemoryMapBar()
        ready_layout.addWidget(self.memory_map)
        self.segments = flat_table(["起始地址", "结束地址", "大小", "区域", "镜像"])
        self.segments.setColumnHidden(4, True)
        ready_layout.addWidget(self.segments)
        # With the build's partitions.yml: every partition on the map, and how much the image writes there.
        self.partition_table = flat_table(["分区", "起始地址", "结束地址", "大小", "写入", "镜像"])
        self.partition_table.hide()
        ready_layout.addWidget(self.partition_table)
        self.detail.addWidget(ready)
        layout.addWidget(self.detail)
        return frame

    def _build_image_list(self) -> QWidget:
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(12)
        head = QHBoxLayout()
        head.setSpacing(14)
        badge = QLabel()
        badge.setObjectName("fileBadge")
        badge.setFixedSize(44, 44)
        badge.setAlignment(Qt.AlignmentFlag.AlignCenter)
        icons.bind(badge, "file", "accent", size=22)
        head.addWidget(badge, 0, Qt.AlignmentFlag.AlignTop)
        names = QVBoxLayout()
        names.setSpacing(4)
        title = QHBoxLayout()
        title.setSpacing(8)
        self.images_title = label("", "name")
        self.images_state = Pill("", "accent")
        self.images_state.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        self.images_state.hide()
        title.addWidget(self.images_title)
        title.addWidget(self.images_state)
        title.addStretch(1)
        names.addLayout(title)
        self.images_note = label("", "muted", wrap=True)
        names.addWidget(self.images_note)
        head.addLayout(names, 1)
        self.add_more_button = button(
            "添加…", self.add_images, icon_name="plus", tooltip=f"再添加镜像，最多 {MAX_IMAGES} 个"
        )
        self.clear_button = button(
            "全部移除", self.images_cleared.emit, variant="ghost", icon_name="x", tooltip="移除全部镜像"
        )
        head.addWidget(self.clear_button, 0, Qt.AlignmentFlag.AlignTop)
        head.addWidget(self.add_more_button, 0, Qt.AlignmentFlag.AlignTop)
        layout.addLayout(head)
        layout.addWidget(divider())
        self.image_grid = QGridLayout()
        self.image_grid.setHorizontalSpacing(14)
        self.image_grid.setVerticalSpacing(8)
        self.image_grid.setColumnStretch(1, 1)
        for column, text in enumerate(("", "镜像", "格式", "写入地址", "大小", "SHA256", "")):
            if text:
                self.image_grid.addWidget(label(text, "key"), 0, column)
        layout.addLayout(self.image_grid)
        return page

    def _fill_image_rows(self) -> None:
        for row in self._image_rows:
            for widget in row["widgets"]:
                widget.setParent(None)
                widget.deleteLater()
        self._image_rows = []
        for index, image in enumerate(self._images):
            file = Path(image["path"])
            dot = QLabel()
            dot.setFixedSize(10, 10)
            dot.setStyleSheet(f"background: {image_color(index)}; border-radius: 5px;")
            name = ElidedLabel(file.name)
            name.setToolTip(str(file))
            fmt = Pill(file.suffix.lstrip(".").upper() or "文件", "neutral")
            fmt.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
            if file.suffix.lower() == ".bin":
                where = line_edit(
                    image.get("base") or "", mono=True, placeholder="必填，如 0x0000C000", width=150
                )
                watch_number(where, f"{file.name} 的写入地址")
                if not where.text():
                    set_prop(where, "invalid", True)
                where.textChanged.connect(lambda text, i=index: self._row_base_changed(i, text))
            else:
                where = label("取自文件", "muted")
            size = label("—", "mono")
            sha = label("—", "mono")
            remove = button(icon_name="x", variant="ghost", tooltip=f"移除 {file.name}")
            remove.clicked.connect(lambda checked=False, i=index: self.image_removed.emit(i))
            widgets = [dot, name, fmt, where, size, sha, remove]
            for column, widget in enumerate(widgets):
                self.image_grid.addWidget(widget, index + 1, column, Qt.AlignmentFlag.AlignVCenter)
            self._image_rows.append({"widgets": widgets, "base": where, "size": size, "sha": sha})

    def _row_base_changed(self, index: int, text: str) -> None:
        if 0 <= index < len(self._images):
            self._images[index]["base"] = text
            self.base_changed.emit()

    def _build_actions(self) -> QFrame:
        frame, layout = card(margins=(18, 14, 18, 14), spacing=12)
        self.action_card = frame
        self.result = Banner()
        self.result.close_button.clicked.connect(self._sync_status)
        layout.addWidget(self.result)
        row = QHBoxLayout()
        row.setSpacing(18)
        self.reset_before = QCheckBox("烧录前复位")
        self.reset_before.setChecked(True)
        self.reset_before.setToolTip("先复位并暂停目标，避免正在运行的程序干扰擦写")
        self.run_after = QCheckBox("完成后复位运行")
        self.run_after.setChecked(True)
        self.run_after.setToolTip("校验通过后复位目标并运行新固件；不勾选则保持暂停")
        self.preserve = QCheckBox("保留未覆盖数据")
        self.preserve.setChecked(True)
        self.preserve.setToolTip("镜像只覆盖擦除块的一部分时，先读出块内其余字节，擦写后再写回")
        for check in (self.reset_before, self.run_after, self.preserve):
            row.addWidget(check)
        row.addStretch(1)
        self.verify_button = button(
            "仅校验",
            self.verify_requested.emit,
            icon_name="check",
            tooltip="只读取目标并与文件逐字节比较，不写入",
        )
        self.program_button = button(
            "烧录",
            self.program_requested.emit,
            variant="primary",
            icon_name="download",
            size="large",
            tooltip="擦写、烧录并逐字节校验（F5）",
        )
        self.program_button.setMinimumWidth(128)
        row.addWidget(self.verify_button)
        row.addWidget(self.program_button)
        layout.addLayout(row)

        self.status = AutoStack()
        self.hint = label("", "hint", wrap=True)
        self.status.addWidget(self.hint)
        progress = QWidget()
        line = QHBoxLayout(progress)
        line.setContentsMargins(0, 0, 0, 0)
        line.setSpacing(10)
        self.phase = label("", "secondary")
        self.phase.setMinimumWidth(96)
        self.progress = QProgressBar()
        self.progress.setTextVisible(False)
        self.progress.setFixedHeight(6)
        self.percent = label("", "mono")
        self.percent.setMinimumWidth(36)
        self.elapsed = label("", "muted")
        self.elapsed.setMinimumWidth(44)
        self.cancel_button = button(
            "取消",
            self.cancel_requested.emit,
            variant="ghost",
            icon_name="stop",
            tooltip="在安全边界停止；已经开始的擦写可能留下不完整的内容",
        )
        line.addWidget(self.phase)
        line.addWidget(self.progress, 1)
        line.addWidget(self.percent)
        line.addWidget(self.elapsed)
        line.addWidget(self.cancel_button)
        self.status.addWidget(progress)
        layout.addWidget(self.status)
        return frame

    # file selection

    def choose_file(self) -> None:
        start = self._path or (self._recent[0] if self._recent else "")
        paths, _ = QFileDialog.getOpenFileNames(self, "选择固件（可多选）", start, FIRMWARE_FILTER)
        if len(paths) == 1:
            self.file_chosen.emit(paths[0])
        elif paths:
            self.files_chosen.emit(paths[:MAX_IMAGES])

    def add_images(self) -> None:
        start = self._path or (self._recent[0] if self._recent else "")
        paths, _ = QFileDialog.getOpenFileNames(self, "添加镜像", start, FIRMWARE_FILTER)
        if paths:
            self.images_added.emit(paths)

    def path(self) -> str:
        """The first image; the only one unless several were chosen."""
        return self._path

    def paths(self) -> list[str]:
        return [image["path"] for image in self._images]

    def image_entries(self) -> list[dict]:
        """``{"path", "base"}`` of each image, as typed; for a single file the base is the BIN field."""
        if len(self._images) == 1:
            return [{"path": self._path, "base": self.base.text()}]
        return [dict(image) for image in self._images]

    def multiple(self) -> bool:
        return len(self._images) > 1

    def is_bin(self) -> bool:
        return self._path.lower().endswith(".bin")

    def set_path(self, path: str) -> None:
        self.set_images([{"path": path, "base": self.base.text()}] if path else [])

    def set_images(self, images: list[dict]) -> None:
        """Show these images: ``{"path", "base"}``, where base is the BIN address text. One image uses the
        single-file card; several are listed, each with its own BIN address."""
        self._images = [{"path": image["path"], "base": image.get("base") or ""} for image in images]
        self._path = self._images[0]["path"] if self._images else ""
        self._summary = None
        self.views.setCurrentIndex(1 if self._images else 0)
        several = len(self._images) > 1
        self.heads.setCurrentIndex(1 if several else 0)
        self.segments.setColumnHidden(4, not several)
        self.partition_table.setColumnHidden(5, not several)
        if several:
            self.images_title.setText(f"{len(self._images)} 个镜像")
            self._fill_image_rows()
            self.add_more_button.setEnabled(len(self._images) < MAX_IMAGES)
        elif self._images:
            file = Path(self._path)
            self.file_name.setText(file.name)
            self.file_dir.setText(str(file.parent))
            self.format_pill.set_state(file.suffix.lstrip(".").upper() or "文件", "neutral")
            self.bin_row.setVisible(self.is_bin())
            if self._images[0]["base"]:
                self.base.setText(self._images[0]["base"])
        if self._images:
            self.show_inspecting()
        self.set_file_state("", "neutral")
        self._update_recent_menu()

    def set_recent(self, paths: list[str]) -> None:
        self._recent = list(paths)
        self.recent_list.clear()
        existing = [path for path in self._recent if Path(path).is_file()]
        for path in existing:
            item = QListWidgetItem()
            item.setData(Qt.ItemDataRole.UserRole, path)
            item.setToolTip(path)
            item.setSizeHint(QSize(0, 38))
            row = QWidget()
            line = QHBoxLayout(row)
            line.setContentsMargins(10, 0, 10, 0)
            line.setSpacing(10)
            glyph = QLabel()
            icons.bind(glyph, "file", "text_muted", size=16)
            line.addWidget(glyph)
            line.addWidget(QLabel(Path(path).name))
            folder = ElidedLabel(str(Path(path).parent), "muted")
            folder.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
            line.addWidget(folder, 1)
            self.recent_list.addItem(item)
            self.recent_list.setItemWidget(item, row)
        self.recent_list.setFixedHeight(len(existing) * 38 + 4)
        self.recent_card.setVisible(bool(existing))
        self._update_recent_menu()

    def _update_recent_menu(self) -> None:
        self.recent_menu.clear()
        others = [path for path in self._recent if path != self._path and Path(path).is_file()]
        for path in others:
            action = self.recent_menu.addAction(Path(path).name)
            action.setToolTip(path)
            action.triggered.connect(lambda checked=False, p=path: self.file_chosen.emit(p))
        if not others:
            self.recent_menu.addAction("没有其他最近文件").setEnabled(False)
        self.recent_menu.addSeparator()
        self.recent_menu.addAction("清除记录", self.recent_cleared.emit)

    def _copy_sha(self) -> None:
        if self._summary:
            QApplication.clipboard().setText(self._summary["sha256"])

    # image summary

    def base_address(self) -> int | None:
        """The BIN base address, or None for formats that carry their own addresses."""
        return number(self.base.text(), "BIN 写入地址") if self.is_bin() else None

    def image_specs(self) -> list[dict]:
        """``{"path", "base_address"}`` of each image, as requests take them; checks the BIN addresses."""
        if len(self._images) == 1:
            return [{"path": self._path, "base_address": self.base_address()}]
        specs = []
        for image in self._images:
            spec = {"path": image["path"]}
            if image["path"].lower().endswith(".bin"):
                name = Path(image["path"]).name
                if not image["base"].strip():
                    raise ToolError(f"请填写 {name} 的写入地址：BIN 不含地址信息")
                spec["base_address"] = number(image["base"], f"{name} 的写入地址")
            specs.append(spec)
        return specs

    def params(self) -> dict:
        if not self._path:
            raise ToolError("请先选择固件文件")
        options = {
            "kind": "program",
            "preserve": self.preserve.isChecked(),
            "run_after": self.run_after.isChecked(),
            "reset_before": self.reset_before.isChecked(),
        }
        if len(self._images) > 1:
            return {**options, "images": self.image_specs()}
        return {**options, "path": self._path, "base_address": self.base_address()}

    def summary(self) -> dict | None:
        return self._summary

    def _clear_stats(self) -> None:
        for value in (self.stat_size, self.stat_segments, self.stat_modified, self.sha):
            value.setText("—")
            value.setToolTip("")
        self.copy_sha.setEnabled(False)

    def show_inspecting(self) -> None:
        self._summary = None
        self._clear_stats()
        self.detail.setCurrentIndex(0)

    def show_image(self, summary: dict) -> None:
        self._summary = summary
        if len(self._images) > 1:
            images = summary.get("images", [])
            for row, image in zip(self._image_rows, images):
                row["size"].setText(human_size(image["size"]))
                row["size"].setToolTip(f"{image['size']:,} 字节")
                row["sha"].setText(f"{image['sha256'][:8]}…")
                row["sha"].setToolTip(image["sha256"])
            regions = len(summary["segments"])
            self.images_note.setText(
                f"合计 {human_size(summary['size'])} · {regions} 段 · 按地址顺序一起擦写，共用的擦除块只擦一次"
            )
            self._render_layout()
            self.detail.setCurrentIndex(2)
            return
        self.stat_size.setText(human_size(summary["size"]))
        self.stat_size.setToolTip(f"{summary['size']:,} 字节")
        self.stat_segments.setText(str(len(summary["segments"])))
        mtime = summary.get("mtime")
        self.stat_modified.setText(when(datetime.fromtimestamp(mtime)) if mtime else "—")
        sha = summary["sha256"]
        self.sha.setText(f"{sha[:8]}…{sha[-8:]}")
        self.sha.setToolTip(sha)
        self.copy_sha.setEnabled(True)
        self._render_layout()
        self.detail.setCurrentIndex(2)

    def show_image_error(self, message: str) -> None:
        self._summary = None
        self._clear_stats()
        for row in self._image_rows:
            row["size"].setText("—")
            row["sha"].setText("—")
        if len(self._images) > 1:
            self.images_note.setText("")
        self.image_error.show_message("error", "无法解析固件", message)
        self.detail.setCurrentIndex(1)

    def set_regions(self, regions: list[dict]) -> None:
        self._regions = list(regions)
        if self._summary:
            self._render_layout()

    def _render_layout(self) -> None:
        segments = self._summary["segments"]
        images = self._summary.get("images") or []
        names = [image["name"] for image in images] if len(images) > 1 else []
        overlaps = self._summary.get("overlaps") or []
        self.memory_map.set_layout(
            segments, self._regions, names, overlaps, self._summary.get("partitions") or []
        )
        note, role = ("", "muted") if self._regions else ("连接过目标后，按芯片内存布局显示", "muted")
        source = self._summary.get("partition_file")
        error, mismatch = self._summary.get("partition_error"), self._summary.get("partition_mismatch")
        inferred = bool(self._summary.get("partitions_inferred"))
        heads, tips = [], []
        if source:
            heads, tips = ["分区取自 " + Path(source).name], [native_path(source)]
        elif error or mismatch:
            heads, tips = ["分区表无法解析" if error else "分区表与固件不符"], [error or mismatch]
        elif inferred:
            tips = [f"固件所在目录及往上 {SEARCH_DEPTH} 层没有 {PARTITION_FILE}。"]
        if inferred:  # Only without a usable table.
            heads.append("分区按镜像推断")
            tips += [INFERRED_PARTITIONS] if error or mismatch else [INFERRED_PARTITIONS, ADD_PARTITIONS]
        self.map_note.setToolTip("\n".join(tips))
        if heads:
            note = "，".join(heads) + (" · " + note if note else "")
        for segment in segments if not overlaps else ():
            region = region_at(self._regions, segment["address"]) if self._regions else {"kind": "flash"}
            if region is None or region["kind"] != "flash":
                note, role = f"{hex_address(segment['address'])} 不在目标的 Flash 内，烧录会被拒绝", "danger"
                break
            if not region.get("erasable", True):
                note, role = f"含 {region['name']} 配置区的地址段，本工具不写入配置区", "danger"
                break
        if overlaps:
            note, role = "地址重叠的部分标为红色", "danger"
            self.overlap_note.show_message(
                "error", "镜像之间有地址重叠，不能烧录", f"{overlap_message(names, overlaps)}。"
            )
        else:
            self.overlap_note.clear()
        self.map_note.setText(note)
        set_prop(self.map_note, "role", role)
        partitions = self.memory_map.partitions()
        self.segments.setVisible(not partitions)
        self.partition_table.setVisible(bool(partitions))
        for row in self._image_rows:  # The map then shows partition colours, not the images' dots.
            row["widgets"][0].setVisible(not partitions)
        if partitions:
            self._fill_partitions(segments, partitions, names)
            return
        rows = []
        for segment in segments:
            region = region_at(self._regions, segment["address"])
            owner = segment.get("image", 0)
            rows.append(
                [
                    hex_address(segment["address"]),
                    hex_address(segment["address"] + segment["length"] - 1),
                    human_size(segment["length"]),
                    region["name"] if region else "—",
                    names[owner] if owner < len(names) else "",
                ]
            )
        fill_table(self.segments, rows, mono={0, 1})

    def _fill_partitions(self, segments: list[dict], partitions: list[dict], names: list[str]) -> None:
        """One row per partition on the map, and one per range written outside every partition."""
        written: dict[int, list] = {}
        outside = []
        for segment in segments:
            start, end, owner = (
                segment["address"],
                segment["address"] + segment["length"],
                segment.get("image", 0),
            )
            for low, high, partition in split_by_partitions(start, end, partitions):
                if partition is None:
                    outside.append((low, high, owner))
                else:
                    written.setdefault(id(partition), []).append((low, high, owner))
        entries = [(p["address"], p["size"], p, written.get(id(p), [])) for p in partitions]
        entries += [(low, high - low, None, [(low, high, owner)]) for low, high, owner in outside]
        entries.sort(key=lambda entry: entry[0])
        table = self.partition_table
        fill_table(table, [["", "", "", "", "", ""] for _ in entries], max_rows=16)
        mono, muted = mono_font(12), QBrush(QColor(theme.current().text_muted))
        ratio = table.devicePixelRatioF()
        for row, (address, size, partition, pieces) in enumerate(entries):
            amount = union_size((low, high) for low, high, _ in pieces)  # Overlapping images count once.
            role = partition["role"] if partition else "other"
            owners = sorted({owner for *_, owner in pieces})
            if not amount:
                filled = "不写入"
            elif partition is None:
                filled = human_size(amount)
            else:  # How full the partition gets, which matters most for the application's.
                share = amount / size
                filled = f"{human_size(amount)} · {'<1%' if share < 0.01 else f'{share:.0%}'}"
            values = [
                partition["name"] if partition else "分区外",
                hex_address(address),
                hex_address(address + size - 1),
                human_size(size),
                filled,
                "、".join(names[owner] for owner in owners if owner < len(names)),
            ]
            for column, value in enumerate(values):
                item = QTableWidgetItem(value)
                if column in (1, 2):
                    item.setFont(mono)
                if not amount:
                    item.setForeground(muted)
                table.setItem(row, column, item)
            name = table.item(row, 0)
            name.setIcon(QIcon(swatch(partition_color(role), 10, ratio)))
            name.setToolTip(
                (partition.get("note") or ROLE_NAMES[role]) if partition else "镜像在这里的数据不属于任何分区"
            )
            if pieces:
                table.item(row, 4).setToolTip(
                    "\n".join(
                        f"{range_text(low, high - low)}  {human_size(high - low)}" for low, high, _ in pieces
                    )
                )

    def refresh_colors(self) -> None:
        """Colours painted outside the stylesheet: the map and the partition swatches."""
        self.memory_map.update()
        if self._summary and not self.partition_table.isHidden():
            self._render_layout()

    def set_file_state(self, text: str, level: str) -> None:
        for pill in (self.file_state, self.images_state):
            pill.set_state(text, level)
            pill.setVisible(bool(text))

    # actions

    def set_inputs_enabled(self, enabled: bool, add: bool = True) -> None:
        """``add``: whether more images may be added (the backend must support several)."""
        for widget in (
            self.choose_button,
            self.change_button,
            self.recent_button,
            self.recent_list,
            self.base,
            self.reset_before,
            self.run_after,
            self.preserve,
            self.clear_button,
        ):
            widget.setEnabled(enabled)
        self.add_button.setEnabled(enabled and add)
        self.add_more_button.setEnabled(enabled and add and len(self._images) < MAX_IMAGES)
        for row in self._image_rows:
            for widget in (row["base"], row["widgets"][-1]):
                widget.setEnabled(enabled)

    def set_busy(self, busy: bool) -> None:
        self.status.setCurrentIndex(1 if busy else 0)
        if busy:
            self.result.clear()
            self.set_progress("准备中…", None)
            self.elapsed.setText("")
            self.cancel_button.setEnabled(True)
        self._sync_status()

    def set_progress(self, phase: str, value: int | None) -> None:
        self.phase.setText(phase)
        if value is None:
            self.progress.setRange(0, 0)
            self.percent.setText("")
        else:
            self.progress.setRange(0, 100)
            self.progress.setValue(value)
            self.percent.setText(f"{value}%")

    def set_elapsed(self, seconds: float) -> None:
        """The time so far and, once the progress allows a guess, about how long is left."""
        text = f"{seconds:.1f} s"
        value = self.progress.value() if self.progress.maximum() == 100 else 0
        if 5 <= value < 100 and seconds >= 2:
            text += f" · 约剩 {max(1, round(seconds * (100 - value) / value))} s"
        self.elapsed.setText(text)

    def set_hint(self, text: str) -> None:
        self.hint.setText(text)

    def show_banner(self, level: str, title: str, body: str = "", action=None) -> None:
        self.result.show_message(level, title, body, action)
        self._sync_status()

    def clear_banner(self) -> None:
        self.result.clear()
        self._sync_status()

    def _sync_status(self) -> None:
        # A result replaces the hint until it is closed; progress always shows.
        self.status.setVisible(self.status.currentIndex() == 1 or self.result.isHidden())

    def set_drag_active(self, active: bool) -> None:
        set_prop(self.drop_zone, "active", active)
        set_prop(self.file_card, "active", active)


# --- memory -----------------------------------------------------------------------------------


class MemoryPage(Page):
    read_requested = Signal()
    write_requested = Signal()
    export_requested = Signal()

    def __init__(self, parent=None):
        super().__init__("内存读写", "按地址读取、导出 Flash / RAM 的内容，或写入少量数据", parent)
        self._regions: list[dict] = []
        self.mode = Segmented(["读取", "写入"])
        self.header_actions.addWidget(self.mode, 0, Qt.AlignmentFlag.AlignBottom)
        self.views = QStackedWidget()
        self.views.addWidget(self._build_read())
        self.views.addWidget(self._build_write())
        self.mode.changed.connect(self.views.setCurrentIndex)
        self.body.addWidget(self.views, 1)

    def _build_read(self) -> QWidget:
        frame, layout = card(margins=(18, 16, 18, 12), spacing=12)
        toolbar = QHBoxLayout()
        toolbar.setSpacing(8)
        self.address = line_edit("0x00000000", mono=True, width=130)
        watch_number(self.address, "读取地址")
        self.length = line_edit("0x100", mono=True, width=100)
        watch_number(self.length, "读取长度")
        toolbar.addWidget(label("地址", "field"))
        toolbar.addWidget(self.address)
        toolbar.addSpacing(6)
        toolbar.addWidget(label("长度", "field"))
        toolbar.addWidget(self.length)
        self.region_button = button(
            "区域", icon_name="map", variant="ghost", tooltip="跳到某个内存区域的起始地址"
        )
        self.region_menu = QMenu(self.region_button)
        self.region_button.setMenu(self.region_menu)
        toolbar.addWidget(self.region_button)
        toolbar.addStretch(1)
        self.copy_button = button("复制", self._copy, icon_name="copy", tooltip="复制表格中的十六进制内容")
        self.export_button = button(
            "导出 BIN…", self.export_requested.emit, icon_name="save", tooltip="保存完整读取结果"
        )
        self.read_button = button("读取", self.read_requested.emit, variant="primary", icon_name="download")
        self.read_button.setMinimumWidth(88)
        for widget in (self.copy_button, self.export_button, self.read_button):
            toolbar.addWidget(widget)
        layout.addLayout(toolbar)
        self.summary = label(
            "地址和长度支持十进制或 0x 十六进制，单次最多 16 MiB。读取不会暂停目标。", "muted", wrap=True
        )
        layout.addWidget(self.summary)
        self.model = HexTableModel(self)
        self.table = QTableView()
        self.table.setObjectName("hexView")
        self.table.setProperty("flat", True)
        self.table.setTextElideMode(Qt.TextElideMode.ElideNone)
        self.table.setModel(self.model)
        self.table.verticalHeader().hide()
        self.table.verticalHeader().setDefaultSectionSize(24)
        self.table.setShowGrid(False)
        self.table.setWordWrap(False)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.NoSelection)
        self.table.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.table.setMinimumHeight(200)
        header = self.table.horizontalHeader()
        header.setSectionResizeMode(QHeaderView.ResizeMode.Fixed)
        header.setHighlightSections(False)
        self.table.setColumnWidth(0, 96)
        for column in range(1, 17):
            self.table.setColumnWidth(column, 30)
        header.setSectionResizeMode(17, QHeaderView.ResizeMode.Stretch)
        self.empty = EmptyState(
            "memory",
            "填好地址和长度后点“读取”，内容按十六进制显示在这里；悬停字节可看地址和 16/32 位值。\n"
            "再次读取同一段地址时，和上次不同的字节标成红色。",
            "memory",
        )
        self.table_stack = QStackedWidget()
        self.table_stack.addWidget(self.empty)
        self.table_stack.addWidget(self.table)
        layout.addWidget(self.table_stack, 1)
        self._update_region_menu()
        return frame

    def _build_write(self) -> QWidget:
        page = QWidget()
        outer = QVBoxLayout(page)
        outer.setContentsMargins(0, 0, 0, 0)
        frame, layout = card(
            "按地址写入",
            "写入前暂停目标。Flash 使用擦写算法，RAM 直接写入；完成后逐字节校验，目标保持暂停。",
        )
        grid = QGridLayout()
        grid.setHorizontalSpacing(14)
        grid.setVerticalSpacing(12)
        grid.setColumnStretch(1, 1)
        self.write_address = line_edit("0x00000000", mono=True, width=150)
        watch_number(self.write_address, "写入地址")
        grid.addWidget(label("写入地址", "field"), 0, 0)
        grid.addWidget(self.write_address, 0, 1, Qt.AlignmentFlag.AlignLeft)
        self.source = Segmented(["十六进制字节", "BIN 文件"])
        grid.addWidget(label("数据来源", "field"), 1, 0)
        grid.addWidget(self.source, 1, 1, Qt.AlignmentFlag.AlignLeft)
        self.sources = AutoStack()
        hex_page = QWidget()
        hex_layout = QVBoxLayout(hex_page)
        hex_layout.setContentsMargins(0, 0, 0, 0)
        hex_layout.setSpacing(6)
        self.data = QPlainTextEdit()
        self.data.setObjectName("dataInput")
        self.data.setPlaceholderText("例如：01 02 A0 FF")
        self.data.setFixedHeight(96)
        self.data.textChanged.connect(self._check_data)
        self.data_hint = label("", "muted")
        hex_layout.addWidget(self.data)
        hex_layout.addWidget(self.data_hint)
        self.sources.addWidget(hex_page)
        file_page = QWidget()
        file_layout = QHBoxLayout(file_page)
        file_layout.setContentsMargins(0, 0, 0, 0)
        file_layout.setSpacing(8)
        self.file = FileDropEdit((".bin",))
        self.file.setPlaceholderText("拖入 BIN 文件，或点击右侧选择")
        self.browse = button("选择…", self._choose_bin, icon_name="folder")
        file_layout.addWidget(self.file, 1)
        file_layout.addWidget(self.browse)
        self.sources.addWidget(file_page)
        self.source.changed.connect(self.sources.setCurrentIndex)
        grid.addWidget(label("数据", "field"), 2, 0, Qt.AlignmentFlag.AlignTop)
        grid.addWidget(self.sources, 2, 1)
        self.write_preserve = QCheckBox("保留擦除块内未覆盖的数据")
        self.write_preserve.setChecked(True)
        self.write_preserve.setToolTip("写入 Flash 时，先读出所涉及擦除块的其余字节，擦写后写回")
        grid.addWidget(self.write_preserve, 3, 1)
        layout.addLayout(grid)
        row = QHBoxLayout()
        row.addStretch(1)
        self.write_button = button(
            "写入并校验…", self.write_requested.emit, variant="primary", icon_name="upload"
        )
        row.addWidget(self.write_button)
        layout.addLayout(row)
        outer.addWidget(frame)
        outer.addStretch(1)
        self._check_data()
        return page

    def _check_data(self) -> None:
        text = self.data.toPlainText()
        if not text.strip():
            self.data_hint.setText("按字节顺序写入；空格和换行会被忽略，不要加 0x 前缀")
            set_prop(self.data_hint, "role", "muted")
            return
        try:
            data = hex_bytes(text)
        except ToolError as exc:
            self.data_hint.setText(str(exc))
            set_prop(self.data_hint, "role", "danger")
        else:
            self.data_hint.setText(f"{len(data):,} 字节")
            set_prop(self.data_hint, "role", "muted")

    def _choose_bin(self) -> None:
        path, _ = QFileDialog.getOpenFileName(self, "选择要写入的 BIN", self.file.text(), "BIN 文件 (*.bin)")
        if path:
            self.set_write_file(path)

    def set_write_file(self, path: str) -> None:
        self.mode.setCurrentIndex(1)
        self.source.setCurrentIndex(1)
        self.file.setText(native_path(path))

    def _copy(self) -> None:
        if self.model.raw:
            QApplication.clipboard().setText(self.model.dump(self.model.PREVIEW_BYTES))

    def set_regions(self, regions: list[dict]) -> None:
        self._regions = list(regions)
        self._update_region_menu()

    def _update_region_menu(self) -> None:
        self.region_menu.clear()
        for region in self._regions:
            text = f"{region['name']}    {hex_address(region['start'])} · {human_size(region['length'])}"
            action = self.region_menu.addAction(text)
            action.triggered.connect(lambda checked=False, r=region: self._jump(r))
        if not self._regions:
            self.region_menu.addAction("连接目标后显示内存区域").setEnabled(False)

    def _jump(self, region: dict) -> None:
        self.address.setText(hex_address(region["start"]))
        try:
            too_long = number(self.length.text()) > region["length"]
        except ToolError:
            too_long = True
        if too_long:
            self.length.setText(f"0x{min(region['length'], 0x1000):X}")

    def read_params(self) -> dict:
        address = number(self.address.text(), "读取地址")
        length = number(self.length.text(), "读取长度")
        address_range(address, length)
        return {"address": address, "length": length}

    def write_params(self) -> dict:
        params = {
            "kind": "write",
            "address": number(self.write_address.text(), "写入地址"),
            "preserve": self.write_preserve.isChecked(),
        }
        if self.source.currentIndex() == 1:
            path = self.file.text().strip()
            if not path:
                raise ToolError("请先选择要写入的 BIN 文件")
            params["path"] = path
        else:
            params["data"] = self.data.toPlainText()
            hex_bytes(params["data"])
        return params

    def show_data(self, address: int, raw: bytes, sha256: str) -> None:
        self.model.set_data(address, raw)
        self.table_stack.setCurrentWidget(self.table)
        text = f"{range_text(address, len(raw))} · {len(raw):,} 字节 · SHA256 {sha256[:16]}…"
        if self.model.compared:
            count = self.model.changed_count
            text += f" · 比上次读取变化 {count:,} 字节（标红）" if count else " · 与上次读取相同"
        if len(raw) > self.model.PREVIEW_BYTES:
            text += f"\n表格只显示前 {human_size(self.model.PREVIEW_BYTES)}；导出 BIN 可得到完整数据。"
        self.summary.setText(text)
        self.summary.setToolTip(f"SHA256：{sha256}")
        self.table.scrollToTop()

    def set_result_actions_enabled(self, enabled: bool) -> None:
        self.copy_button.setEnabled(enabled and bool(self.model.raw))
        self.export_button.setEnabled(enabled and bool(self.model.raw))


# --- erase ------------------------------------------------------------------------------------


class ErasePage(Page):
    erase_range_requested = Signal()
    erase_all_requested = Signal()
    recover_requested = Signal()

    def __init__(self, parent=None):
        super().__init__("擦除", "执行前列出按擦除块对齐后的实际范围，确认后才会擦除", parent)
        self._regions: list[dict] = []
        frame, layout = card("范围擦除", "只擦除指定范围；没有对齐到擦除块的范围会扩展到完整的块。")
        row = QHBoxLayout()
        row.setSpacing(8)
        self.address = line_edit("0x00000000", mono=True, width=140)
        watch_number(self.address, "擦除地址")
        self.length = line_edit("0x1000", mono=True, width=120)
        watch_number(self.length, "擦除长度")
        row.addWidget(label("起始地址", "field"))
        row.addWidget(self.address)
        row.addSpacing(10)
        row.addWidget(label("长度", "field"))
        row.addWidget(self.length)
        row.addStretch(1)
        layout.addLayout(row)
        preview = QHBoxLayout()
        preview.setSpacing(8)
        self.preview_icon = QLabel()
        icons.bind(self.preview_icon, "info", "text_muted", size=16)
        preview.addWidget(self.preview_icon, 0, Qt.AlignmentFlag.AlignTop)
        self.preview = label("", "hint", wrap=True)
        preview.addWidget(self.preview, 1)
        layout.addLayout(preview)
        actions = QHBoxLayout()
        actions.addStretch(1)
        self.erase_range_button = button(
            "擦除范围…", self.erase_range_requested.emit, variant="danger", icon_name="erase"
        )
        actions.addWidget(self.erase_range_button)
        layout.addLayout(actions)
        self.body.addWidget(frame)

        frame, layout = card("整片擦除", "擦除目标上全部可擦除的 Flash（如 RRAM），完成后读回查空。")
        for text in (
            "这不是 Recover / 解锁操作，不会解除 APPROTECT 等读保护",
            "UICR 等配置区是否受影响，取决于芯片的烧写算法",
            "擦除后目标保持暂停；开始后取消可能留下部分擦除的内容",
        ):
            line = QHBoxLayout()
            line.setSpacing(8)
            line.addWidget(label("•", "muted"), 0, Qt.AlignmentFlag.AlignTop)
            line.addWidget(label(text, "hint", wrap=True), 1)
            layout.addLayout(line)
        actions = QHBoxLayout()
        actions.addStretch(1)
        self.erase_all_button = button(
            "整片擦除…", self.erase_all_requested.emit, variant="danger", icon_name="erase"
        )
        actions.addWidget(self.erase_all_button)
        layout.addLayout(actions)
        self.body.addWidget(frame)

        frame, layout = card(
            "Recover · 恢复解锁",
            "仅支持 pyOCD + CMSIS-DAP 的内置 nRF54L15 / nRF54LM20A。普通连接失败时也可直接选择探针执行。",
        )
        layout.addWidget(
            label(
                "将清空固件和 settings，并可能清除 UICR、SICR 等配置。请先备份可读数据。", "hint", wrap=True
            )
        )
        actions = QHBoxLayout()
        actions.addStretch(1)
        self.recover_button = button(
            "Recover 解锁…", self.recover_requested.emit, variant="danger", icon_name="erase"
        )
        actions.addWidget(self.recover_button)
        layout.addLayout(actions)
        self.body.addWidget(frame)
        self.body.addStretch(1)
        self.address.textChanged.connect(self._update_preview)
        self.length.textChanged.connect(self._update_preview)
        self._update_preview()

    def set_regions(self, regions: list[dict]) -> None:
        self._regions = list(regions)
        self._update_preview()

    def range_params(self) -> dict:
        address = number(self.address.text(), "擦除地址")
        length = number(self.length.text(), "擦除长度")
        address_range(address, length)
        return {"kind": "erase_range", "address": address, "length": length}

    def _update_preview(self) -> None:
        try:
            params = self.range_params()
        except ToolError as exc:
            self._set_preview(str(exc), "danger")
            return
        address, length = params["address"], params["length"]
        requested = f"{range_text(address, length)}（{length:,} 字节）"
        if not self._regions:
            self._set_preview(f"请求擦除 {requested}。连接目标后显示对齐到擦除块的实际范围。", "hint")
            return
        region = region_at(self._regions, address)
        if region is None or region["kind"] != "flash" or not region["erasable"]:
            self._set_preview(f"{hex_address(address)} 不在可擦除的 Flash 区域内。", "danger")
            return
        end = region["start"] + region["length"]
        if address + length > end:
            self._set_preview(f"范围超出 {region['name']} 的末尾 {hex_address(end - 1)}。", "danger")
            return
        block = region["blocksize"] or 1
        start = address // block * block
        stop = min(end, -(-(address + length) // block) * block)
        text = (
            f"预计擦除 {range_text(start, stop - start)}，共 {human_size(stop - start)}"
            f"（{(stop - start) // block} 个 {human_size(block)} 擦除块）· {region['name']}"
        )
        if (start, stop) != (address, address + length):
            text += f"。请求的 {requested} 已扩展到完整擦除块"
        self._set_preview(text + "。", "hint")

    def _set_preview(self, text: str, role: str) -> None:
        self.preview.setText(text)
        set_prop(self.preview, "role", role)
        icons.rebind(
            self.preview_icon,
            "alert" if role == "danger" else "info",
            "danger" if role == "danger" else "text_muted",
        )


# --- device -----------------------------------------------------------------------------------


class DevicePage(Page):
    connect_requested = Signal()
    refresh_requested = Signal()
    control_requested = Signal(str)

    FIELDS = (
        ("probe", "探针"),
        ("probe_id", "探针 ID"),
        ("backend", "后端"),
        ("frequency", "SWD 时钟（请求值）"),
        ("connect_mode", "连接模式"),
        ("reset_type", "复位方式"),
    )
    CONTROLS = (
        ("复位运行", "reset", "reset", "按所选复位方式复位目标，然后运行"),
        ("复位并暂停", "reset_halt", "reset", "复位后停在第一条指令"),
        ("暂停", "halt", "pause", "暂停内核"),
        ("继续运行", "resume", "play", "从当前位置继续运行"),
    )

    def __init__(self, parent=None):
        super().__init__("设备与控制", "目标信息、内存布局，以及复位、暂停等运行控制", parent)
        self.views = AutoStack()
        self.views.addWidget(self._build_empty())
        self.views.addWidget(self._build_info())
        self.body.addWidget(self.views)
        self.body.addStretch(1)

    def _build_empty(self) -> QWidget:
        frame, layout = card(margins=(24, 40, 24, 40), spacing=10)
        badge = QLabel()
        badge.setObjectName("fileBadge")
        badge.setFixedSize(56, 56)
        badge.setAlignment(Qt.AlignmentFlag.AlignCenter)
        icons.bind(badge, "chip", "accent", size=26)
        layout.addWidget(badge, 0, Qt.AlignmentFlag.AlignHCenter)
        title = label("未连接目标", "heading")
        title.setAlignment(Qt.AlignmentFlag.AlignCenter)
        layout.addWidget(title)
        note = label("连接后可以查看芯片信息与内存布局，并执行复位、暂停和继续运行。", "muted", wrap=True)
        note.setAlignment(Qt.AlignmentFlag.AlignCenter)
        layout.addWidget(note)
        layout.addSpacing(6)
        self.connect_button = button(
            "连接目标", self.connect_requested.emit, variant="primary", icon_name="plug"
        )
        layout.addWidget(self.connect_button, 0, Qt.AlignmentFlag.AlignHCenter)
        return frame

    def _build_info(self) -> QWidget:
        page = QWidget()
        outer = QVBoxLayout(page)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(16)
        frame, layout = card(spacing=16)
        head = QHBoxLayout()
        head.setSpacing(14)
        badge = QLabel()
        badge.setObjectName("fileBadge")
        badge.setFixedSize(44, 44)
        badge.setAlignment(Qt.AlignmentFlag.AlignCenter)
        icons.bind(badge, "chip", "accent", size=22)
        head.addWidget(badge)
        self.name = label("", "name")
        head.addWidget(self.name)
        self.state_pill = Pill("", "neutral")
        self.state_pill.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        head.addWidget(self.state_pill)
        head.addStretch(1)
        self.refresh_button = button(
            "刷新", self.refresh_requested.emit, variant="ghost", icon_name="refresh"
        )
        head.addWidget(self.refresh_button)
        layout.addLayout(head)
        grid = QGridLayout()
        grid.setHorizontalSpacing(28)
        grid.setVerticalSpacing(12)
        self.fields: dict[str, QLabel] = {}
        for index, (key, title) in enumerate(self.FIELDS):
            box = QVBoxLayout()
            box.setSpacing(3)
            box.addWidget(label(title, "key"))
            value = label("—", "monoStrong" if key == "probe_id" else None)
            value.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
            box.addWidget(value)
            self.fields[key] = value
            grid.addLayout(box, index // 3, index % 3)
        for column in range(3):
            grid.setColumnStretch(column, 1)
        layout.addLayout(grid)
        layout.addWidget(divider())
        controls = QHBoxLayout()
        controls.setSpacing(8)
        controls.addWidget(label("运行控制", "field"))
        controls.addSpacing(6)
        self.controls: list = []
        for text, action, glyph, tip in self.CONTROLS:
            control = button(
                text,
                lambda checked=False, a=action: self.control_requested.emit(a),
                icon_name=glyph,
                tooltip=tip,
            )
            self.controls.append(control)
            controls.addWidget(control)
        controls.addStretch(1)
        layout.addLayout(controls)
        layout.addWidget(
            label(
                "复位方式在连接设置中选择；硬件复位需要接好 nRESET。烧录、写入和擦除会暂停目标，普通读取不会。",
                "muted",
                wrap=True,
            )
        )
        outer.addWidget(frame)
        self.debug = GdbCard()  # The GDB service on this connection (docs/debug-api.md#界面).
        outer.addWidget(self.debug)
        self.console = OpenOcdConsole()  # Shown with the OpenOCD backend only.
        self.console.hide()
        outer.addWidget(self.console)
        regions, regions_layout = card("内存布局", spacing=10)
        self.regions = flat_table(["区域", "类型", "起始地址", "结束地址", "大小", "擦除块"])
        regions_layout.addWidget(self.regions)
        outer.addWidget(regions)
        return page

    def show_info(self, info: dict) -> None:
        self.views.setCurrentIndex(1)
        self.name.setText(info.get("target", ""))
        self.set_state(info.get("state", ""))
        probe_type = info.get("probe_type") or DEFAULT_PROBE_TYPE  # Workers without types: CMSIS-DAP.
        requested, actual = info.get("frequency"), info.get("actual_frequency")
        known = isinstance(actual, int) and not isinstance(actual, bool) and actual > 0
        clock = frequency_text(requested) if requested else "—"
        if known and actual != requested:
            clock += f" · 实际 {frequency_text(actual)}"
        values = {
            "probe": f"{type_name(probe_type)} · {info.get('probe') or '—'}",
            "probe_id": info.get("probe_id") or "—",
            "backend": info.get("backend") or "—",
            "frequency": clock,
            "connect_mode": option_text(CONNECT_MODES, info.get("connect_mode")),
            "reset_type": option_text(RESET_TYPES, info.get("reset_type")),
        }
        for key, value in values.items():
            self.fields[key].setText(value)
        transport = info.get("transport_capabilities")
        self.fields["probe"].setToolTip(
            f"探针支持：{'、'.join(item.upper() for item in transport) or '未知'}；本工具使用 SWD"
            if isinstance(transport, list)
            else ""
        )
        self.fields["frequency"].setToolTip(
            "实际时钟与请求值相同"
            if known and actual == requested
            else ""
            if known
            else "探针没有报告实际使用的时钟，这里是连接时请求的值"
        )
        kinds = {"flash": "Flash", "ram": "RAM"}
        rows = [
            [
                region["name"],
                kinds.get(region["kind"], region["kind"]),
                hex_address(region["start"]),
                hex_address(region["start"] + region["length"] - 1),
                human_size(region["length"]),
                human_size(region["blocksize"]) if region.get("erasable") else "不可擦除",
            ]
            for region in info.get("regions", [])
        ]
        fill_table(self.regions, rows, mono={2, 3}, max_rows=12)

    def set_state(self, state: str) -> None:
        text, level = state_label(state)
        self.state_pill.set_state(text, level)

    def show_disconnected(self) -> None:
        self.views.setCurrentIndex(0)


# --- confirmation -----------------------------------------------------------------------------


class PlanDialog(QDialog):
    """Shows the real, aligned ranges of a write or erase before anything changes."""

    TITLES = {
        "program": "确认烧录",
        "write": "确认按地址写入",
        "restore": "确认恢复备份",
        "erase_range": "确认范围擦除",
        "erase_all": "确认整片擦除",
        "recover": "确认 Recover 恢复解锁",
    }

    def __init__(self, plan: dict, device: dict, demo: bool = False, parent=None):
        super().__init__(parent)
        kind = plan["kind"]
        erase = kind.startswith("erase") or kind == "recover"
        if kind == "recover":
            device = plan
        self.setWindowTitle(self.TITLES[kind])
        self.setMinimumWidth(580)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(24, 22, 24, 20)
        layout.setSpacing(16)
        head = QHBoxLayout()
        head.setSpacing(14)
        badge = QLabel()
        badge.setObjectName("fileBadge")
        badge.setProperty("tone", "danger" if erase else "accent")
        badge.setFixedSize(44, 44)
        badge.setAlignment(Qt.AlignmentFlag.AlignCenter)
        icons.bind(badge, "erase" if erase else "upload", "danger" if erase else "accent", size=22)
        head.addWidget(badge, 0, Qt.AlignmentFlag.AlignTop)
        titles = QVBoxLayout()
        titles.setSpacing(3)
        titles.addWidget(label(self.TITLES[kind], "heading"))
        probe = device.get("probe_id", "")
        titles.addWidget(
            label(
                f"{device.get('target', '')} · {type_name(device.get('probe_type') or DEFAULT_PROBE_TYPE)} "
                f"{short_id(probe)}"
                if probe
                else "",
                "muted",
            )
        )
        head.addLayout(titles, 1)
        layout.addLayout(head)

        details, details_layout = card(margins=(18, 14, 18, 14), spacing=10)
        grid = QGridLayout()
        grid.setHorizontalSpacing(18)
        grid.setVerticalSpacing(10)
        grid.setColumnStretch(1, 1)
        for row, (key, value, mono) in enumerate(self.rows(plan)):
            grid.addWidget(label(key, "key"), row, 0, Qt.AlignmentFlag.AlignTop)
            text = label(value, "monoStrong" if mono else None, wrap=True)
            text.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
            grid.addWidget(text, row, 1)
        details_layout.addLayout(grid)
        layout.addWidget(details)

        for item in plan.get("warnings") or []:
            # Such as a backup from another target: it is allowed, so it must not be missed.
            notice = Banner(closable=False)
            notice.show_message(
                "error", WARNING_TITLES.get(item.get("code"), "请注意"), item.get("message", "")
            )
            layout.addWidget(notice)
        warning = Banner(closable=False)
        warning.show_message("warning", *self.warning(plan))
        layout.addWidget(warning)
        if demo:
            layout.addWidget(
                label("模拟模式：本操作只作用于内存中的模拟数据，不访问硬件。", "muted", wrap=True)
            )
        buttons = QHBoxLayout()
        buttons.addStretch(1)
        self.cancel_button = button("取消", self.reject)
        self.confirm_button = button(
            "确认擦除" if erase else "确认恢复" if kind == "restore" else "确认写入",
            self.accept,
            variant="danger" if erase else "primary",
            icon_name="erase" if erase else "upload",
        )
        if kind == "recover":
            self.confirm_button.setText("执行 Recover")
            self.confirm_button.setEnabled(False)
            self.confirmation = QLineEdit()
            self.confirmation.setPlaceholderText(f"输入 {RECOVER_CONFIRMATION} 确认永久擦除")
            self.confirmation.textChanged.connect(
                lambda value: self.confirm_button.setEnabled(value == RECOVER_CONFIRMATION)
            )
            layout.addWidget(self.confirmation)
        # Enter should never confirm a destructive action by accident.
        self.cancel_button.setDefault(True)
        self.confirm_button.setAutoDefault(False)
        buttons.addWidget(self.cancel_button)
        buttons.addWidget(self.confirm_button)
        layout.addLayout(buttons)
        # Wrapped labels make the default height a guess; fit it to the real width instead.
        self.resize(self.minimumWidth(), layout.totalHeightForWidth(self.minimumWidth()))

    @staticmethod
    def rows(plan: dict) -> list[tuple[str, str, bool]]:
        kind = plan["kind"]
        if kind == "recover":
            return [
                ("探针序列号", plan["probe_id"], True),
                ("所选目标", f"{plan['target']} · SWD {frequency_text(plan['frequency'])}", False),
                ("操作", "CTRL-AP ERASEALL · 复位后读回主 RRAM 查空并断开连接", False),
            ]
        rows = []
        if kind == "restore":
            backup = plan.get("backup") or {}
            target = backup.get("target") or {}
            parts = [
                plan["name"],
                DATA_FORMAT_NAMES.get(plan.get("format", ""), ""),
                f"{plan['size']:,} 字节",
            ]
            rows.append(("备份", " · ".join(filter(None, parts)), False))
            source = f"{created_text(backup.get('created', ''), seconds=True)} · 目标 {target.get('id') or '未记录'}"
            if backup.get("note"):
                source += f" · {backup['note']}"
            rows.append(("来源", source, False))
            if plan.get("sha256"):
                rows.append(("SHA256", hash_text(plan["sha256"]), True))
            else:  # One BIN file per range: each one's hash is its range's.
                rows.append(("各段 SHA256", segment_hashes(plan["segments"]), True))
            rows.append(("写入范围", ranges_text(plan["segments"]), True))
            if plan.get("skipped"):
                rows.append(("不写入", ranges_text(plan["skipped"]), True))
        elif "segments" in plan:
            rows.append(("数据", f"{plan['name']} · {plan['size']:,} 字节", False))
            images = plan.get("images") or []
            if plan.get("sha256") is None and len(images) > 1:
                rows.append(("镜像", "\n".join(f"{i['name']}  {i['sha256'][:16]}…" for i in images), True))
            else:
                rows.append(("SHA256", hash_text(plan["sha256"]), True))
            rows.append(("写入范围", ranges_text(plan["segments"]), True))
        if plan.get("erase_ranges"):
            rows.append(("擦除范围", ranges_text(plan["erase_ranges"]), True))
            rows.append(
                ("擦除合计", f"{human_size(plan['erase_bytes'])}（{plan['erase_bytes']:,} 字节）", False)
            )
        if kind == "erase_range" and plan.get("requested_address") is not None:
            address = number(plan["requested_address"])
            length = number(plan["requested_length"])
            rows.append(("请求范围", f"{range_text(address, length)}（{length:,} 字节）", True))
        if kind in {"program", "write", "restore"}:
            if plan.get("memory_kind") == "flash":
                rows.append(
                    (
                        "未覆盖字节",
                        "先读出，擦写后写回" if plan.get("preserve") else "不保留，可能变为 0xFF",
                        False,
                    )
                )
            rows.append(("完成后", "复位运行" if plan.get("run_after") else "目标保持暂停", False))
        else:
            rows.append(("完成后", "读回查空，目标保持暂停", False))
        return rows

    @staticmethod
    def warning(plan: dict) -> tuple[str, str]:
        kind = plan["kind"]
        if kind == "recover":
            return (
                "不可撤销，确认后无法取消",
                "将永久清空固件和 settings，可能清除 UICR、SICR 等配置。请核对所选探针连接的实际芯片，执行期间请勿断电。",
            )
        if kind == "erase_all":
            return (
                "全部可擦除 Flash 将被清空",
                "这不是 Recover 解锁；UICR 等配置区是否受影响取决于芯片烧写算法。开始后取消可能留下部分擦除的内容。",
            )
        if kind == "erase_range":
            return (
                "范围内的数据将被删除",
                "请核对上面已对齐到擦除块的边界。开始后取消可能留下部分擦除的内容。",
            )
        if plan.get("memory_kind") == "ram":
            return "将直接写入 RAM", "写入前会暂停目标；完成后保持暂停，可在设备页继续运行。"
        if kind == "restore":
            return (
                "芯片上这些范围的当前内容将被备份覆盖",
                "写入前先擦除涉及的擦除块，完成后逐字节读回校验。开始后取消可能留下不完整的内容。",
            )
        return "写入会先擦除涉及的擦除块", "开始后取消可能留下不完整的内容。"
