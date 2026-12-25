"""Main window: navigation rail, connection bar, pages, log console and the task pipeline.

Every user action runs as a *flow*: it connects first when needed (finding the probe first if
none is known), runs one or more worker commands, and ends with a result on the page that
started it. Routine failures are shown inline; only destructive plans open a dialog.

RTT capture lives in the worker and reports through events, so it never holds a flow. Bytes to
send queue here and go out one ``rtt_send`` at a time while no flow needs the worker. The variable
watch does the same: its commands are short flows, its samples arrive as ``watch_*`` events.
"""

from __future__ import annotations

import base64
import html
import os
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Callable

from PySide6.QtCore import (
    QByteArray,
    QElapsedTimer,
    QFileSystemWatcher,
    QProcess,
    QSize,
    QStandardPaths,
    Qt,
    QTimer,
)
from PySide6.QtGui import QActionGroup, QGuiApplication, QKeySequence, QShortcut
from PySide6.QtWidgets import (
    QApplication,
    QButtonGroup,
    QDialog,
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QMainWindow,
    QMenu,
    QMessageBox,
    QProgressBar,
    QSplitter,
    QStackedWidget,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from daplink_tools import __version__
from daplink_tools.core.backup import (
    backup_name,
    list_backups,
    load_backup,
    plan_ranges,
    unique_stem,
    write_backup,
)
from daplink_tools.core.compare import backup_source, chip_source, compare, file_source
from daplink_tools.core.images import MAX_IMAGES
from daplink_tools.core.models import ToolError
from daplink_tools.core.probes import type_name
from daplink_tools.core.recovery import RECOVER_CONFIRMATION, recovery_target
from daplink_tools.paths import (
    absolute_path,
    default_backup_dir,
    folder_from,
    relative_path,
    saved_dir,
    tool_root,
)
from daplink_tools.settings import load_profile, local_paths, profile_paths, save_profile

from . import icons, theme
from .backup_page import BackupPage
from .client import WorkerClient
from .compare_page import ComparePage, report_name
from .diagnostics_page import MAX_MMIO, DiagnosticsPage
from .inspector import ImageInspector
from .pages import (
    DATA_FORMAT_NAMES,
    FIRMWARE_SUFFIXES,
    NO_PROBE_HINT,
    ConnectionBar,
    DevicePage,
    ErasePage,
    MemoryPage,
    PlanDialog,
    ProgramPage,
    fingerprint,
    frequency_text,
    state_label,
    when,
)
from .probe_model import parse_discovery
from .rtt_page import ELF_SUFFIXES, RttPage, RttPlaceholder, RttWindow, locate_text
from .serial_page import SerialPage
from .tasks import Tasks
from .watch_page import WatchPage
from .widgets import Banner, Console, LinkPill, Pill, button, human_size, native_path, range_text, vline

PAGES = ("program", "memory", "erase", "backup", "compare", "device", "rtt", "watch", "diagnostics")
OLD_PAGES = ("program", "memory", "erase", "device", "rtt")  # Settings saved the page as an index here.
NAVIGATION = (
    ("烧录", "download"),
    ("内存", "memory"),
    ("擦除", "erase"),
    ("备份", "archive"),
    ("比对", "compare"),
    ("设备", "device"),
    ("终端", "terminal"),  # RTT or a serial port; the pages switch between them (docs/serial-api.md#界面)
    ("变量", "chart"),
    ("诊断", "pulse"),
)
SECTIONS = {"rtt": "terminal"}  # A page's hue (theme.SECTIONS) when its key is not the page's own.
MAX_READ_RANGES = 256
THEME_MODES = (("system", "跟随系统", "monitor"), ("light", "浅色", "sun"), ("dark", "深色", "moon"))
MAX_RECENT = 8
OPENOCD_NO_FLASH = (
    "OpenOCD 的目标配置没有覆盖 Flash 的 flash bank：烧录、擦除和恢复备份不可用；"
    "读写内存、RTT、变量、诊断和 GDB 服务照常可用。需要烧录时请在连接设置中改用 pyOCD 后端。"
)
PHASES = {
    "recover": "Recover 解锁中，请勿断电…",
    "discover": "查找探针…",
    "connect": "连接目标…",
    "disconnect": "断开连接…",
    "verify": "读回校验…",
    "read": "读取中…",
    "info": "读取状态…",
    "control": "控制目标…",
    "discard": "放弃预览…",
    "rtt_start": "开始 RTT 采集…",
    "rtt_stop": "停止 RTT 采集…",
    "rtt_pause": "暂停 RTT 采集…",
    "rtt_resume": "恢复 RTT 采集…",
    "rtt_record": "更改日志保存…",
    "read_ranges": "读取中…",
    "watch_start": "开始采样…",
    "watch_pause": "暂停采样…",
    "watch_resume": "继续采样…",
    "watch_stop": "停止采样…",
    "core_snapshot": "读取快照…",
    "read_mmio": "读取外设寄存器…",
    "gdb_start": "启动 GDB 服务…",
    "gdb_stop": "停止 GDB 服务…",
    "openocd_command": "执行 OpenOCD 命令…",
    "flow_run": "自动验证…",
}
PREPARE_PHASES = {"program": "检查固件…", "write": "检查写入范围…", "restore": "检查备份…"}
EXECUTE_PHASES = {
    "program": "擦写…",
    "write": "写入…",
    "restore": "恢复…",
    "erase_range": "擦除…",
    "erase_all": "整片擦除…",
}
EXECUTE_FAILURES = {
    "program": "烧录失败",
    "write": "写入失败",
    "restore": "恢复失败",
    "erase_range": "擦除失败",
    "erase_all": "整片擦除失败",
}
FAILURES = {
    "recover": "Recover 失败",
    "discover": "查找探针失败",
    "connect": "连接失败",
    "disconnect": "断开失败",
    "prepare": "检查未通过",
    "verify": "校验失败",
    "read": "读取失败",
    "read_ranges": "读取芯片失败",
    "info": "读取目标状态失败",
    "control": "目标控制失败",
    "discard": "操作失败",
    "rtt_start": "无法开始 RTT 采集",
    "rtt_stop": "停止采集失败",
    "rtt_pause": "暂停采集失败",
    "rtt_resume": "恢复采集失败",
    "rtt_send": "RTT 发送失败",
    "rtt_record": "无法更改日志保存",
    "watch_start": "无法开始采样",
    "watch_pause": "暂停采样失败",
    "watch_resume": "无法继续采样",
    "watch_stop": "停止采样失败",
    "core_snapshot": "读取快照失败",
    "read_mmio": "读取外设失败",
    "gdb_start": "无法启动 GDB 服务",
    "gdb_stop": "停止 GDB 服务失败",
    "gdb_status": "读取 GDB 服务状态失败",
    "openocd_command": "OpenOCD 命令失败",
    "flow_run": "无法运行流程",
}
# Titles for the error codes of docs/probe-api.md; the message below the title stays the worker's.
PROBE_FAILURES = {
    "PROBE_DRIVER_UNAVAILABLE": "探针驱动不可用",
    "PROBE_NOT_FOUND": "未找到探针",
    "PROBE_ID_AMBIGUOUS": "无法区分探针",
    "PROBE_BUSY": "探针被占用",
    "PROBE_TYPE_UNSUPPORTED": "不支持的探针类型",
    "BACKEND_UNSUPPORTED": "不支持的后端",
    "TARGET_CONNECT_FAILED": "无法连接目标",
}
# After these the probe list may be out of date; it is refreshed quietly.
STALE_PROBES = {"PROBE_DRIVER_UNAVAILABLE", "PROBE_NOT_FOUND", "PROBE_ID_AMBIGUOUS"}
RTT_PILLS = {
    "searching": ("RTT 查找中", "accent"),
    "running": ("RTT 接收中", "success"),
    "paused": ("RTT 已暂停", "warning"),
    "disconnected": ("RTT 等待重连", "warning"),
    "error": ("RTT 出错", "danger"),
}
WATCH_PILLS = {
    "running": ("变量采样中", "success"),
    "paused": ("变量采样暂停", "warning"),
    "waiting": ("采样等待重连", "warning"),
    "error": ("变量采样出错", "danger"),
}
# Flows that connect without reset or halt, whatever the connection bar says; for the log.
ATTACH_PURPOSES = {"watch_start": "变量采样", "core_snapshot": "读取快照", "read_mmio": "读取外设"}
WATCH_DONE = {
    "watch_start": "已开始采样",
    "watch_pause": "采样已暂停",
    "watch_resume": "已继续采样",
    "watch_stop": "采样已停止",
}
RTT_DONE = {
    "rtt_start": "已开始采集",
    "rtt_stop": "采集已停止",
    "rtt_pause": "采集已暂停",
    "rtt_resume": "已恢复采集",
    "rtt_record": "已更改日志保存",
}
# Programming reports erase/write and then read-back; one bar covers both. Restoring a backup too.
PROGRAM_WEIGHTS = {"擦写": (0, 85), "读回校验": (85, 15)}
WEIGHTED_FLOWS = {"program", "restore"}
CONTROL_TEXT = {"reset": "复位运行", "reset_halt": "复位并暂停", "halt": "暂停", "resume": "继续运行"}


AFTER_STATES = {
    "RUNNING": "目标运行中",
    "HALTED": "目标已暂停",
    "SLEEPING": "目标处于睡眠",
    "RESET": "目标仍处于复位状态",
    "LOCKUP": "目标锁死",
}


def after_text(plan: dict, data: dict) -> tuple[str, bool]:
    """What the target does after a verified write, and whether a reset that was asked for left it in a
    state that needs checking."""
    state = str(data.get("state") or "").upper()
    if not plan.get("run_after"):
        return ("目标保持暂停" if state == "HALTED" else AFTER_STATES.get(state, "目标状态未确认")), False
    if state == "RUNNING":
        return "已复位运行", False
    if state == "SLEEPING":
        return "已复位，目标处于睡眠", False
    return AFTER_STATES.get(state, "目标状态未确认"), True


def default_settings_path() -> str:
    folder = QStandardPaths.writableLocation(QStandardPaths.StandardLocation.AppConfigLocation)
    return str(Path(folder) / "settings.local.json")


# --- file work for the storage pages, run off the UI thread (ui/tasks.py) ----------------------


def save_backup(folder: str, result: dict, job: dict, session: dict) -> dict:
    """Write what ``read_ranges`` returned as a backup in ``folder``; returns its summary."""
    captured = [{**item, "data": base64.b64decode(item["data"], validate=True)} for item in result["ranges"]]
    target = session["target"]
    stem = unique_stem(folder, backup_name(target["id"] or "target", job["pieces"], job["regions"]))
    read = {"state_before": result.get("state_before", ""), "halted": result.get("halted", False)}
    backup = write_backup(
        stem,
        captured,
        regions=job["regions"],
        target=target,
        probe=session["probe"],
        read={**read, "frequency": session.get("frequency")},
        note=job["note"],
        data_format=job.get("format", "ihex"),
    )
    return backup.summary()


def check_backup(path: str) -> dict:
    return load_backup(path).summary()


def load_side(spec: dict):
    if spec["kind"] == "backup":
        return backup_source(spec["path"])
    return file_source(spec["path"], spec.get("base_address"))


def compare_files(left: dict, right: dict, merge_gap: int):
    return compare(load_side(left), load_side(right), merge_gap)


def compare_chip(other, chip_left: bool, result: dict, session: dict, merge_gap: int):
    chip = chip_source(result, session)
    return compare(chip, other, merge_gap) if chip_left else compare(other, chip, merge_gap)


@dataclass
class Flow:
    """One user action from click to result; it may span several worker commands."""

    kind: str
    origin: str
    then: Callable[[], None] | None = None
    cancelled: bool = False
    attach: bool = False  # Connect without reset or halt, whatever the connection bar says.
    local: bool = False  # Working on files in this process right now (writing a backup, comparing).
    data: dict = field(default_factory=dict)  # What the flow was asked for, for later steps.
    timer: QElapsedTimer = field(default_factory=QElapsedTimer)

    def seconds(self) -> float:
        return self.timer.elapsed() / 1000


@dataclass
class PendingSend:
    """Bytes for one RTT down channel; ``data`` shrinks as the target takes them."""

    channel: int
    data: bytes
    stream: str
    generation: int
    started: bool = False


class MainWindow(QMainWindow):
    def __init__(
        self,
        demo: bool = False,
        profile: str | None = None,
        settings_path: str | None = None,
        demo_scenario: str = "",
    ):
        super().__init__()
        self.demo = demo
        simulated = f"模拟模式 · {demo_scenario}" if demo_scenario else "模拟模式"
        self._title = f"DAPLink Tools {__version__}" + (f" · {simulated}" if demo else "")
        self.setWindowTitle(self._title)
        self.setMinimumSize(960, 640)
        self.resize(1180, 780)
        self.setAcceptDrops(True)
        self.connected = False
        self._device: dict = {}
        self._known_regions: dict = {}
        self._flow: Flow | None = None
        self._plan: dict | None = None
        self._command = ""
        self._confirming = False
        self._image: dict | None = None
        self._inspect_token = -1
        self._inspect_reason = ""
        self._file_signature = None
        self._file_updated: datetime | None = None
        self._last_flash: dict | None = None
        self._recent: list[str] = []
        self._unseen_errors = 0
        self._discovery_seen: tuple | None = None  # What the log last said about probes and drivers.
        self._error: tuple[str, dict] | None = None  # The failing command's error event, for its code.
        self._read_job: dict | None = None  # What a read_ranges in flight is for: a backup or a comparison.
        self._quiet_discover = False
        self._console_height = 220
        self._rtt_geometry = QByteArray()  # Where the terminal's own window was last.
        self._gdb: dict = {"state": "stopped", "owner": "tool"}  # The GDB service (docs/debug-api.md).
        self._serial_geometry = QByteArray()  # The serial terminal's own window.
        self._serial_listed = False  # The port list has been asked for since the worker started.
        self._applying_theme = False
        # RTT sends run between flows, one ``rtt_send`` at a time, without blocking the window.
        self._sends: deque[PendingSend] = deque()
        self._lane = False  # An rtt_send is in flight.
        self._lane_item: PendingSend | None = None
        self._deferred: tuple[str, dict] | None = None  # A flow's command waiting for that send.
        self._closing = False
        self._profile_base = ""  # The folder of the project file being applied (relative paths in flows).
        self._settings_path = settings_path or default_settings_path()
        settings, problem = self._read_settings()
        ui = settings.get("ui") if isinstance(settings.get("ui"), dict) else {}
        mode = ui.get("theme")
        self._theme_mode = mode if mode in {"system", "light", "dark"} else "system"
        self._apply_theme()  # Before building, so widgets start with the right colours.

        self.client = WorkerClient(demo, self, scenario=demo_scenario if demo else "")
        self.inspector = ImageInspector(self)
        self.storage = Tasks(self)  # Backup listing, checking and writing, one at a time.
        self.comparer = Tasks(self)  # Comparisons and their reports.
        self.watcher = QFileSystemWatcher(self)
        self._inspect_timer = self._timer(300, self._inspect)
        self._change_timer = self._timer(400, self._check_file)
        self._done_timer = self._timer(8000, self._clear_done)
        self._send_timer = self._timer(40, self._rtt_pump)
        self._tick = QTimer(self)
        self._tick.setInterval(100)
        self._tick.timeout.connect(self._tick_elapsed)
        self._build()
        self._wire()
        self._sync_theme_controls()
        self._restore(settings, ui)
        if profile:
            self._load_profile(profile)
        self._append_log(
            "INFO",
            "模拟模式：所有数据只保存在内存中，不访问硬件。"
            if demo
            else "后端启动中。连接失败时不会自动整片擦除解锁。",
        )
        if problem:
            self._append_log("WARNING", problem)
        self._update_enabled()
        QTimer.singleShot(0, self.client.start)

    def _timer(self, msecs: int, callback) -> QTimer:
        timer = QTimer(self)
        timer.setSingleShot(True)
        timer.setInterval(msecs)
        timer.timeout.connect(callback)
        return timer

    # --- layout -------------------------------------------------------------------------------

    def _build(self) -> None:
        central = QWidget()
        central.setObjectName("central")
        self.setCentralWidget(central)
        shell = QHBoxLayout(central)
        shell.setContentsMargins(0, 0, 0, 0)
        shell.setSpacing(0)
        shell.addWidget(self._build_rail())
        content = QWidget()
        content.setObjectName("content")
        column = QVBoxLayout(content)
        column.setContentsMargins(0, 0, 0, 0)
        column.setSpacing(0)
        self.connection = ConnectionBar()
        column.addWidget(self.connection)
        # While the GDB service owns the target, every page says so here (docs/debug-api.md#界面).
        self.gdb_banner = Banner(closable=False)
        banner_box = QWidget()
        banner_layout = QVBoxLayout(banner_box)
        banner_layout.setContentsMargins(24, 10, 24, 0)
        banner_layout.addWidget(self.gdb_banner)
        self.gdb_banner.hide()
        banner_box.setVisible(False)
        self.gdb_banner_box = banner_box
        column.addWidget(banner_box)
        self.pages = QStackedWidget()
        self.pages.currentChanged.connect(lambda _: self._sync_gdb_banner())
        self.pages.setObjectName("pages")
        self.pages.setMinimumHeight(240)
        self.program = ProgramPage()
        self.memory = MemoryPage()
        self.erase = ErasePage()
        self.backup = BackupPage()
        self.compare = ComparePage()
        self.device = DevicePage()
        self.rtt = RttPage()
        # The RTT entry holds the page, or a placeholder while the page has a window of its own.
        self.rtt_slot = QStackedWidget()
        self.rtt_placeholder = RttPlaceholder()
        self.rtt_slot.addWidget(self.rtt)
        self.rtt_slot.addWidget(self.rtt_placeholder)
        self.rtt_window: RttWindow | None = None
        self.serial = SerialPage()
        self.serial_slot = QStackedWidget()
        self.serial_placeholder = RttPlaceholder(
            name="串口终端", note="端口照常收发。关闭那个窗口，终端会回到这里。", mode="serial"
        )
        self.serial_slot.addWidget(self.serial)
        self.serial_slot.addWidget(self.serial_placeholder)
        self.serial_window: RttWindow | None = None
        # The terminal entry shows the RTT page or the serial page; their "RTT / 串口" switch chooses.
        self.terminal_slot = QStackedWidget()
        self.terminal_slot.addWidget(self.rtt_slot)
        self.terminal_slot.addWidget(self.serial_slot)
        self.variables = WatchPage()
        self.diagnostics = DiagnosticsPage()
        for index, page in enumerate(
            (
                self.program,
                self.memory,
                self.erase,
                self.backup,
                self.compare,
                self.device,
                self.terminal_slot,
                self.variables,
                self.diagnostics,
            )
        ):
            self.pages.addWidget(page)
            if page is not self.terminal_slot:  # The terminals keep their compact header row.
                page.set_badge(NAVIGATION[index][1], SECTIONS.get(PAGES[index], PAGES[index]))
        self.console_panel = self._build_console()
        self.splitter = QSplitter(Qt.Orientation.Vertical)
        self.splitter.setChildrenCollapsible(False)
        self.splitter.setHandleWidth(1)
        self.splitter.addWidget(self.pages)
        self.splitter.addWidget(self.console_panel)
        self.splitter.setStretchFactor(0, 1)
        self.splitter.setStretchFactor(1, 0)
        self.console_panel.hide()
        column.addWidget(self.splitter, 1)
        column.addWidget(self._build_status())
        shell.addWidget(content, 1)

        more = self.connection.more_menu
        self.load_action = more.addAction("打开项目配置…", self._load_profile_dialog)
        more.addAction("保存项目配置…", self._save_profile_dialog)
        more.addSeparator()
        more.addAction("导出日志…", self._save_log)
        more.addSeparator()
        more.addAction("关于 DAPLink Tools", self._about)

    def _build_rail(self) -> QFrame:
        rail = QFrame()
        rail.setObjectName("rail")
        rail.setFixedWidth(76)
        layout = QVBoxLayout(rail)
        layout.setContentsMargins(8, 14, 8, 12)
        layout.setSpacing(4)  # Nine entries of 52 px fit the minimum window height (docs/ui-design.md).
        brand = QLabel()
        brand.setObjectName("brandMark")
        brand.setFixedSize(36, 36)
        brand.setAlignment(Qt.AlignmentFlag.AlignCenter)
        brand.setToolTip(f"DAPLink Tools {__version__}")
        icons.bind(brand, "chip", "accent_text", size=20)
        layout.addWidget(brand, 0, Qt.AlignmentFlag.AlignHCenter)
        layout.addSpacing(14)
        self.nav = QButtonGroup(self)
        self.nav.setExclusive(True)
        for index, (text, glyph) in enumerate(NAVIGATION):
            item = QToolButton()
            item.setObjectName("navButton")
            item.setText(text)
            item.setCheckable(True)
            item.setCursor(Qt.CursorShape.PointingHandCursor)
            item.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextUnderIcon)
            item.setIconSize(QSize(20, 20))
            item.setFixedSize(60, 52)
            item.setToolTip(f"{text}（Ctrl+{index + 1}）")
            section = SECTIONS.get(PAGES[index], PAGES[index])
            item.setProperty("section", section)
            icons.bind(item, glyph, "rail_text", checked_role=f"section:{section}:rail", size=20)
            self.nav.addButton(item, index)
            layout.addWidget(item, 0, Qt.AlignmentFlag.AlignHCenter)
        self.nav.button(0).setChecked(True)
        layout.addStretch(1)
        self.theme_button = QToolButton()
        self.theme_button.setObjectName("railButton")
        self.theme_button.setIconSize(QSize(18, 18))
        self.theme_button.setFixedSize(40, 40)
        self.theme_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.theme_button.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
        menu = QMenu(self.theme_button)
        self.theme_actions = QActionGroup(self)
        self.theme_actions.setExclusive(True)
        for mode, text, _glyph in THEME_MODES:
            action = menu.addAction(text)
            action.setCheckable(True)
            action.setData(mode)
            self.theme_actions.addAction(action)
        self.theme_actions.triggered.connect(lambda action: self._set_theme(action.data()))
        self.theme_button.setMenu(menu)
        icons.bind(self.theme_button, "monitor", "rail_text", size=18)
        layout.addWidget(self.theme_button, 0, Qt.AlignmentFlag.AlignHCenter)
        return rail

    def _build_console(self) -> QFrame:
        panel = QFrame()
        panel.setObjectName("consolePanel")
        panel.setMinimumHeight(120)
        layout = QVBoxLayout(panel)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)
        head = QHBoxLayout()
        head.setContentsMargins(14, 6, 8, 2)
        head.setSpacing(2)
        head.addWidget(QLabel("操作日志"))
        head.addStretch(1)
        for text, callback, tip in (
            ("复制", self._copy_log, "复制全部日志"),
            ("导出…", self._save_log, "保存为文本文件，便于反馈问题"),
            ("清空", self._clear_log, "清空日志"),
        ):
            head.addWidget(button(text, callback, variant="console", tooltip=tip))
        head.addWidget(
            button(
                callback=lambda: self._set_console(False),
                variant="console",
                icon_name="x",
                icon_role="text_muted",
                tooltip="收起日志（Ctrl+L）",
            )
        )
        layout.addLayout(head)
        self.console = Console()
        layout.addWidget(self.console, 1)
        return panel

    def _build_status(self) -> QFrame:
        bar = QFrame()
        bar.setObjectName("statusBar")
        bar.setFixedHeight(32)
        layout = QHBoxLayout(bar)
        layout.setContentsMargins(8, 0, 12, 0)
        layout.setSpacing(8)
        self.log_button = button(
            "日志",
            self._toggle_console,
            variant="ghost",
            icon_name="log",
            tooltip="显示或隐藏操作日志（Ctrl+L）",
        )
        self.log_button.setCheckable(True)
        layout.addWidget(self.log_button)
        self.error_badge = Pill("0", "danger")
        self.error_badge.setToolTip("有新的错误，打开日志查看详情")
        self.error_badge.hide()
        layout.addWidget(self.error_badge)
        layout.addWidget(vline())
        self.backend_label = QLabel()
        layout.addWidget(self.backend_label)
        self.rtt_pill = LinkPill()
        self.rtt_pill.setToolTip("RTT 采集在后台进行，点击打开 RTT 终端")
        self.rtt_pill.clicked.connect(self._show_rtt)
        self.rtt_pill.hide()
        layout.addWidget(self.rtt_pill)
        self.watch_pill = LinkPill()
        self.watch_pill.setToolTip("变量采样在后台进行，点击打开变量页")
        self.watch_pill.clicked.connect(lambda: self._navigate(PAGES.index("watch")))
        self.watch_pill.hide()
        layout.addWidget(self.watch_pill)
        self.gdb_pill = LinkPill()
        self.gdb_pill.setToolTip("GDB 服务正在使用目标，点击打开设备页")
        self.gdb_pill.clicked.connect(lambda: self._navigate(PAGES.index("device")))
        self.gdb_pill.hide()
        layout.addWidget(self.gdb_pill)
        layout.addStretch(1)
        self.task_label = QLabel()
        self.task_label.setObjectName("statusTask")
        self.task_progress = QProgressBar()
        self.task_progress.setTextVisible(False)
        self.task_progress.setFixedSize(120, 6)
        self.task_time = QLabel()
        self.task_time.setMinimumWidth(42)
        self.task_cancel = button(
            "取消", self._cancel, variant="ghost", icon_name="stop", tooltip="在安全边界停止当前任务"
        )
        for widget in (self.task_label, self.task_progress, self.task_time, self.task_cancel):
            layout.addWidget(widget)
        self.restart_button = button(
            "重启后端",
            self._restart_backend,
            variant="ghost",
            icon_name="refresh",
            tooltip="重新启动硬件后端进程",
        )
        layout.addWidget(self.restart_button)
        if self.demo:
            demo = Pill("模拟模式", "warning")
            demo.setToolTip("所有操作只作用于内存中的模拟数据，不访问硬件")
            layout.addWidget(demo)
        layout.addWidget(vline())
        shield = QLabel()
        icons.bind(shield, "shield", "success", size=14)
        layout.addWidget(shield)
        unlock = QLabel("自动解锁已关闭")
        unlock.setToolTip("连接失败时不会自动整片擦除解锁芯片，芯片数据不会因为连接而被清除")
        layout.addWidget(unlock)
        return bar

    def _wire(self) -> None:
        self.nav.idClicked.connect(self._navigate)
        bar = self.connection
        bar.refresh_requested.connect(self._refresh_probes)
        bar.connect_requested.connect(self._connect_clicked)
        bar.disconnect_requested.connect(self._disconnect)
        bar.target.currentTextChanged.connect(lambda _: (self._apply_known_regions(), self._update_hint()))
        bar.frequency.currentIndexChanged.connect(lambda _: self._update_hint())
        bar.probe.currentIndexChanged.connect(lambda _: self._update_enabled())
        program = self.program
        program.program_requested.connect(self._flash)
        program.verify_requested.connect(self._verify)
        program.cancel_requested.connect(self._cancel)
        flows = program.flows
        flows.run_requested.connect(self._flow_run)
        flows.cancel_requested.connect(self._cancel)
        flows.snapshot_requested.connect(self._open_flow_snapshot)
        flows.ports = lambda: [
            str(self.serial.port_combo.itemData(i))
            for i in range(self.serial.port_combo.count())
            if self.serial.port_combo.itemData(i)
        ]
        flows.elf = lambda: self.rtt.elf.text().strip()
        self.client.flow_event.connect(flows.step_event)
        program.file_chosen.connect(self._choose_firmware)
        program.files_chosen.connect(self._choose_images)
        program.images_added.connect(self._add_images)
        program.image_removed.connect(self._remove_image)
        program.images_cleared.connect(lambda: self._flow is None and self._set_images([]))
        program.base_changed.connect(self._base_changed)
        program.recent_cleared.connect(self._clear_recent)
        program.run_after.toggled.connect(lambda _: self._update_hint())
        self.memory.read_requested.connect(self._read)
        self.memory.write_requested.connect(self._write)
        self.memory.export_requested.connect(self._export_memory)
        self.erase.erase_range_requested.connect(self._erase_range)
        self.erase.erase_all_requested.connect(self._erase_all)
        self.erase.recover_requested.connect(self._recover)
        backup = self.backup
        backup.backup_requested.connect(self._backup)
        backup.restore_requested.connect(self._restore_backup)
        backup.compare_requested.connect(self._compare_backup)
        backup.refresh_requested.connect(self._scan_backups)
        backup.folder_changed.connect(lambda _: self._scan_backups())
        backup.selection_changed.connect(self._check_backup)
        self.compare.compare_requested.connect(self._compare)
        self.compare.export_requested.connect(self._export_report)
        self.device.connect_requested.connect(self._connect_clicked)
        self.device.refresh_requested.connect(self._refresh_info)
        self.device.control_requested.connect(self._control)
        rtt = self.rtt
        rtt.start_requested.connect(self._rtt_start)
        rtt.stop_requested.connect(lambda: self._rtt_command("rtt_stop"))
        rtt.pause_requested.connect(lambda: self._rtt_command("rtt_pause"))
        rtt.resume_requested.connect(lambda: self._rtt_command("rtt_resume"))
        rtt.send_requested.connect(self._rtt_send)
        rtt.cancel_send_requested.connect(self._rtt_cancel_sends)
        rtt.resume_target_requested.connect(lambda: self._control("resume", "rtt"))
        rtt.keep_requested.connect(self._rtt_keep)
        rtt.detach_requested.connect(
            lambda detached: self._detach_rtt() if detached else self._dock_rtt(True)
        )
        self.rtt_placeholder.show_requested.connect(self._raise_rtt_window)
        self.rtt_placeholder.dock_requested.connect(lambda: self._dock_rtt(True))
        rtt.elf.textChanged.connect(self.variables.set_rtt_elf)
        serial = self.serial
        serial.open_requested.connect(self._serial_open)
        serial.close_requested.connect(
            lambda: self._serial_request("serial_close", {"port": self._serial_port()})
        )
        serial.refresh_requested.connect(self._serial_refresh)
        serial.settings_changed.connect(
            lambda changes: self._serial_request("serial_set", {"port": self._serial_port(), **changes})
        )
        serial.send_bytes_requested.connect(self._serial_send)
        serial.keep_requested.connect(
            lambda keep: self._serial_request("serial_record", {"port": self._serial_port(), "keep": keep})
        )
        serial.detach_requested.connect(
            lambda detached: self._detach_serial() if detached else self._dock_serial(True)
        )
        self.serial_placeholder.show_requested.connect(self._raise_serial_window)
        self.serial_placeholder.dock_requested.connect(lambda: self._dock_serial(True))
        for widget in (rtt, serial, self.rtt_placeholder, self.serial_placeholder):
            widget.mode_requested.connect(self._set_terminal_mode)
        self.connection.probe.currentIndexChanged.connect(lambda _: self._sync_serial_probe())
        variables = self.variables
        variables.start_requested.connect(self._watch_start)
        variables.pause_requested.connect(lambda: self._watch_command("watch_pause"))
        variables.resume_requested.connect(lambda: self._watch_command("watch_resume"))
        variables.stop_requested.connect(lambda: self._watch_command("watch_stop"))
        diagnostics = self.diagnostics
        diagnostics.snapshot_requested.connect(self._take_snapshot)
        diagnostics.read_requested.connect(self._read_registers)
        diagnostics.logged.connect(self._append_log)
        # The ELF of the other pages, offered on the diagnostics page and used when it has none.
        rtt.elf.textChanged.connect(diagnostics.set_rtt_elf)
        variables.elf_edit.textChanged.connect(diagnostics.set_watch_elf)
        client = self.client
        client.rtt_event.connect(self._rtt_event)
        client.watch_event.connect(self._watch_event)
        client.serial_event.connect(self._serial_event)
        client.debug_event.connect(self._debug_event)
        self.device.debug.start_requested.connect(self._gdb_start)
        self.device.debug.stop_requested.connect(self._gdb_stop)
        rtt.elf.textChanged.connect(lambda _: self._update_debug_executable())
        self.device.console.command_requested.connect(self._openocd_command)
        client.ready_changed.connect(self._ready_changed)
        client.busy_changed.connect(self._busy_changed)
        client.connection_changed.connect(self._connection_changed)
        client.result.connect(self._result)
        client.error_detail.connect(self._error_detail)
        client.failed.connect(self._failed)
        client.progress.connect(self._progress)
        client.log.connect(self._append_log)
        client.process.stateChanged.connect(lambda _: self._update_enabled())
        self.inspector.finished.connect(self._inspected)
        self.inspector.failed.connect(self._inspect_failed)
        self.watcher.fileChanged.connect(lambda _: self._change_timer.start())
        self.watcher.directoryChanged.connect(lambda _: self._change_timer.start())
        QGuiApplication.styleHints().colorSchemeChanged.connect(self._system_scheme_changed)
        shortcuts = [
            ("F5", self._flash_shortcut),
            ("Ctrl+Return", lambda: self.pages.currentIndex() == 0 and self._flash()),
            ("Ctrl+O", self._open_shortcut),
            ("Ctrl+L", self._toggle_console),
            *[(f"Ctrl+{index + 1}", lambda i=index: self._navigate(i)) for index in range(len(PAGES))],
        ]
        for keys, callback in shortcuts:
            QShortcut(QKeySequence(keys), self).activated.connect(callback)

    # --- theme --------------------------------------------------------------------------------

    def _set_theme(self, mode: str) -> None:
        self._theme_mode = mode if mode in {"system", "light", "dark"} else "system"
        self._apply_theme()
        self._sync_theme_controls()

    def _apply_theme(self) -> None:
        if self._applying_theme:
            return
        self._applying_theme = True
        try:
            hints = QGuiApplication.styleHints()
            if hasattr(hints, "setColorScheme"):  # Qt 6.8+: also switches the Windows title bar.
                hints.setColorScheme(
                    {"light": Qt.ColorScheme.Light, "dark": Qt.ColorScheme.Dark}.get(
                        self._theme_mode, Qt.ColorScheme.Unknown
                    )
                )
            dark = hints.colorScheme() == Qt.ColorScheme.Dark
            theme.apply(QApplication.instance(), theme.resolve(self._theme_mode, dark))
            icons.refresh()
            if hasattr(self, "program"):
                self.program.refresh_colors()
                self.memory.table.viewport().update()
                self.backup.refresh_colors()
                self.compare.refresh_colors()
                self.variables.refresh_colors()
                self.diagnostics.refresh_colors()
        finally:
            self._applying_theme = False

    def _system_scheme_changed(self, *_args) -> None:
        if self._theme_mode == "system":
            self._apply_theme()

    def _sync_theme_controls(self) -> None:
        for mode, text, glyph in THEME_MODES:
            if mode == self._theme_mode:
                icons.rebind(self.theme_button, glyph)
                self.theme_button.setToolTip(f"外观：{text}")
        for action in self.theme_actions.actions():
            action.setChecked(action.data() == self._theme_mode)

    # --- navigation and console ---------------------------------------------------------------

    def _sync_gdb_banner(self) -> None:
        # The device page has the service itself; elsewhere the banner says why the target is unavailable.
        self.gdb_banner_box.setVisible(self.gdb_owned and self._current_page() != "device")

    def _navigate(self, index: int) -> None:
        self.pages.setCurrentIndex(index)
        item = self.nav.button(index)
        if not item.isChecked():
            item.setChecked(True)
        if PAGES[index] == "backup":
            self._scan_backups()  # Files may have been added or removed outside the tool.
        self._update_task_area()

    def _current_page(self) -> str:
        return PAGES[self.pages.currentIndex()]

    # --- the terminal's own window --------------------------------------------------------------

    @property
    def rtt_detached(self) -> bool:
        return self.rtt_window is not None and self.rtt_window.page is self.rtt

    def _show_rtt(self) -> None:
        self._set_terminal_mode("rtt")
        if self.rtt_detached:
            self._raise_rtt_window()
        else:
            self._navigate(PAGES.index("rtt"))

    def _detach_rtt(self, activate: bool = True) -> None:
        """Move the RTT page to a window of its own; capture and the view carry on unchanged."""
        if self.rtt_detached:
            self._raise_rtt_window()
            return
        if self.rtt_window is None:
            self.rtt_window = RttWindow(f"RTT 终端 · {self.windowTitle()}")
            self.rtt_window.closed.connect(lambda: self._dock_rtt(False))
            self.rtt_window.flash_requested.connect(self._flash_from_rtt_window)
            if not self._rtt_geometry.isEmpty():
                self.rtt_window.restoreGeometry(self._rtt_geometry)
        self.rtt_slot.removeWidget(self.rtt)
        self.rtt_window.put(self.rtt)
        self.rtt_slot.setCurrentWidget(self.rtt_placeholder)
        self.rtt.set_detached(True)
        if activate:
            self._raise_rtt_window()
        else:
            self.rtt_window.show()

    def _dock_rtt(self, show: bool) -> None:
        """Put the page back in the main window; ``show`` also brings it into view there."""
        if not self.rtt_detached:
            return
        window = self.rtt_window
        self._rtt_geometry = window.saveGeometry()
        window.take()
        self.rtt_slot.insertWidget(0, self.rtt)
        self.rtt_slot.setCurrentWidget(self.rtt)
        self.rtt.set_detached(False)
        window.hide()
        if show:
            self._navigate(PAGES.index("rtt"))
            self.raise_()
            self.activateWindow()

    def _raise_rtt_window(self) -> None:
        window = self.rtt_window
        if window is None:
            return
        if window.isMinimized():
            window.showNormal()
        else:
            window.show()
        window.raise_()
        window.activateWindow()

    # --- the serial terminal (docs/serial-api.md) -------------------------------------------------

    @property
    def terminal_mode(self) -> str:
        return "serial" if self.terminal_slot.currentIndex() == 1 else "rtt"

    def _set_terminal_mode(self, mode: str) -> None:
        """The terminal entry shows the RTT page or the serial page; both keep receiving."""
        self.terminal_slot.setCurrentIndex(1 if mode == "serial" else 0)
        if mode == "serial" and not self._serial_listed and self.client.ready:
            self._serial_refresh()

    @property
    def serial_detached(self) -> bool:
        return self.serial_window is not None and self.serial_window.page is self.serial

    def _detach_serial(self, activate: bool = True) -> None:
        if self.serial_detached:
            self._raise_serial_window()
            return
        if self.serial_window is None:
            self.serial_window = RttWindow(f"串口终端 · {self.windowTitle()}")
            self.serial_window.closed.connect(lambda: self._dock_serial(False))
            self.serial_window.flash_requested.connect(self._flash_from_rtt_window)
            if not self._serial_geometry.isEmpty():
                self.serial_window.restoreGeometry(self._serial_geometry)
        self.serial_slot.removeWidget(self.serial)
        self.serial_window.put(self.serial)
        self.serial_slot.setCurrentWidget(self.serial_placeholder)
        self.serial.set_detached(True)
        if activate:
            self._raise_serial_window()
        else:
            self.serial_window.show()

    def _dock_serial(self, show: bool) -> None:
        if not self.serial_detached:
            return
        window = self.serial_window
        self._serial_geometry = window.saveGeometry()
        window.take()
        self.serial_slot.insertWidget(0, self.serial)
        self.serial_slot.setCurrentWidget(self.serial)
        self.serial.set_detached(False)
        window.hide()
        if show:
            self._set_terminal_mode("serial")
            self._navigate(PAGES.index("rtt"))
            self.raise_()
            self.activateWindow()

    def _raise_serial_window(self) -> None:
        window = self.serial_window
        if window is None:
            return
        if window.isMinimized():
            window.showNormal()
        else:
            window.show()
        window.raise_()
        window.activateWindow()

    def _serial_port(self) -> str:
        """The port the serial page shows: the one it has open, else the one chosen."""
        snapshot = self.serial.snapshot
        return str(snapshot.get("port") or "") if snapshot.get("enabled") else self.serial.selected_port()

    def _serial_request(self, command: str, params: dict | None = None) -> None:
        """Serial requests run beside the foreground task (docs/serial-api.md#调度)."""
        if self.client.serial_request(command, params or {}) is None:
            if command != "serial_ports":
                self.serial.show_banner(
                    "error", "后端未就绪", "串口命令没有发出。可以在状态栏重启后端后重试。"
                )
            if command == "serial_record":
                self.serial.keep_done()

    def _serial_refresh(self) -> None:
        self._serial_listed = True
        self._serial_request("serial_ports")

    def _serial_open(self) -> None:
        try:
            params = self.serial.open_params()
        except ToolError as exc:
            self.serial.show_banner("error", "无法打开串口", str(exc))
            return
        self.serial.clear_banner()
        self._serial_request("serial_open", params)

    def _serial_send(self, data: bytes) -> None:
        params = {"port": self._serial_port(), "data_b64": base64.b64encode(data).decode("ascii")}
        self._serial_request("serial_send", params)

    def _sync_serial_probe(self) -> None:
        probe = self.connection.selected_probe()
        self.serial.set_probe(probe.serial if probe else "")

    def _serial_event(self, event: dict) -> None:
        kind = event.get("event")
        if kind == "result":
            self._serial_result(str(event.get("command") or ""), event.get("result") or {})
        elif kind == "error":
            self._serial_error(str(event.get("command") or ""), event)
        elif event.get("port") == self._serial_port():  # The page shows one port; a flow may use others.
            if kind in ("serial_state", "serial_record"):
                self.serial.set_snapshot(event)
                if kind == "serial_state" and event.get("state") == "disconnected":
                    self._append_log("WARNING", str(event.get("error") or f"串口 {event.get('port')} 已断开"))
                elif kind == "serial_state" and event.get("reason") == "reopened":
                    self._append_log("INFO", f"串口 {event.get('port')} 已重新打开")
            else:
                self.serial.handle_event(event)

    def _serial_result(self, command: str, data: dict) -> None:
        port = data.get("port")
        if command == "serial_ports":
            self.serial.set_ports(data)
        elif command == "serial_send":
            if port == self._serial_port():
                self.serial.sent(data)
        elif command in ("serial_open", "serial_close", "serial_set", "serial_record", "serial_status"):
            if port == self._serial_port() or command == "serial_open":
                self.serial.set_snapshot(data)
            if command == "serial_open":
                self._append_log("INFO", f"已打开串口 {port} · {self.serial.state_title.text()}")
                self._serial_request("serial_ports")  # The list marks it open.
            elif command == "serial_close":
                files = data.get("record_files") or []
                kept = "已保存" if data.get("record_keep", True) else "未保存，下次打开这个端口或退出时删除"
                where = f"；日志在 {native_path(str(Path(files[0]).parent))}（{kept}）" if files else ""
                self._append_log("INFO", f"已关闭串口 {port}{where}")
                self._serial_request("serial_ports")
            elif command == "serial_record":
                self.serial.keep_done()
                self._append_log(
                    "INFO",
                    "串口日志将保存"
                    if data.get("record_keep")
                    else "串口日志改为不保存：下次打开这个端口或退出程序时删除",
                )

    def _serial_error(self, command: str, event: dict) -> None:
        titles = {
            "serial_ports": "无法列出串口",
            "serial_open": "无法打开串口",
            "serial_close": "无法关闭串口",
            "serial_set": "设置没有生效",
            "serial_send": "发送失败",
            "serial_record": "无法更改日志保存",
        }
        title = titles.get(command, "串口命令失败")
        message = str(event.get("message") or "")
        self._append_log("ERROR", f"{title}：{message}")
        self.serial.show_banner("error", title, message)
        if command == "serial_record":
            self.serial.keep_done()
        elif command == "serial_set":
            self.serial.set_snapshot(self.serial.snapshot)  # The settings in use, again.
        elif command == "serial_send":
            self.serial.note(f"上一条没有发出：{message}", "error")

    # --- automatic verification (docs/flow-api.md) -------------------------------------------------

    def _flow_run(self, params: dict) -> None:
        flow = self._start_flow("flow_run", "flow")
        if flow is None:
            return
        flow.data = params
        self.program.flows.run_started()
        name, steps = params["flow"]["name"], len(params["flow"]["steps"])
        self._append_log("INFO", f"开始自动验证：{name}（{steps} 个步骤），报告目录 {params['report_dir']}")
        self._with_connection(lambda: self._submit("flow_run", params))

    def _on_flow_run(self, report: dict) -> None:
        from daplink_tools.flow.report import RESULT_TEXT, summary_lines

        self.program.flows.run_finished(report)
        result = report.get("result", "")
        level = {"passed": "INFO", "cancelled": "WARNING"}.get(result, "ERROR")
        for line in summary_lines(report):
            self._append_log(level if line.startswith("结果") else "INFO", line)
        files = report.get("files") or {}
        if files.get("report"):
            self._append_log("INFO", f"自动验证报告：{files['report']}")
        self._finish(done=f"自动验证{RESULT_TEXT.get(result, result)}")

    def _open_flow_snapshot(self, path: str) -> None:
        self._navigate(PAGES.index("diagnostics"))
        self.diagnostics.open_snapshot(path)

    # --- the debug service (docs/debug-api.md) ----------------------------------------------------

    @property
    def gdb_owned(self) -> bool:
        return self._gdb.get("owner") == "gdb"

    def confirm_gdb_takeover(self, busy: list[str]) -> bool:
        """RTT capture or the watch must stop before the GDB service takes the target."""
        names = "和".join(busy)
        answer = QMessageBox.question(
            self,
            "启动 GDB 服务",
            f"{names}正在进行。GDB 服务需要独占目标，启动前会先停止{names}。\n\n要继续吗？",
        )
        return answer == QMessageBox.StandardButton.Yes

    def confirm_gdb_clients(self, action: str) -> bool:
        """With GDB clients attached, disconnecting or closing ends their sessions: ask first."""
        clients = self._gdb.get("clients") or []
        if self._gdb.get("state") != "attached" or not clients:
            return True
        answer = QMessageBox.question(
            self,
            action,
            f"有 {len(clients)} 个 GDB 客户端已连接，{action}会断开它们的调试会话。\n\n要继续吗？",
        )
        return answer == QMessageBox.StandardButton.Yes

    def _gdb_start(self, params: dict) -> None:
        busy = []
        if self.rtt.snapshot.get("enabled"):
            busy.append(("rtt", "RTT 采集"))
        if self.variables.active:
            busy.append(("watch", "变量采样"))
        if busy and not self.confirm_gdb_takeover([name for _, name in busy]):
            return
        flow = self._start_flow("gdb_start", "device")
        if flow is None:
            return
        flow.data = {"params": params, "stop": [key for key, _ in busy]}
        self._with_connection(self._gdb_next)

    def _gdb_next(self) -> None:
        flow = self._flow
        if flow is None:
            return
        pending = flow.data.get("stop") or []
        if pending:
            self._submit(f"{pending.pop(0)}_stop")
        else:
            self._submit("gdb_start", flow.data["params"])

    def _gdb_stop(self) -> None:
        if not self.confirm_gdb_clients("停止 GDB 服务"):
            return
        if self._start_flow("gdb_stop", "device"):
            self._submit("gdb_stop")

    def _on_gdb(self, command: str, data: dict) -> None:
        self._apply_gdb(data)
        if command == "gdb_start":
            port = data.get("port")
            self._append_log(
                "INFO",
                f"GDB 服务已启动，监听 {data.get('address')}:{port}；"
                f"在 GDB 中输入 target extended-remote localhost:{port}",
            )
            self._finish(done="GDB 服务已启动")
            return
        state = str(data.get("target_state") or "")
        after = f"；{AFTER_STATES[state]}" if state in AFTER_STATES else ""
        self._append_log("INFO", f"GDB 服务已停止，目标交还本工具{after}")
        if state:
            self._device["state"] = state
            self.device.set_state(state)
            self.rtt.set_target(True, state)
        self._finish(done="GDB 服务已停止")

    def _apply_gdb(self, snapshot: dict) -> None:
        self._gdb = dict(snapshot)
        self.device.debug.set_snapshot(snapshot)
        if self.gdb_owned:
            port = snapshot.get("port")
            clients = snapshot.get("clients") or []
            if clients:
                peers = "、".join(str(client.get("peer") or "客户端") for client in clients)
                where, pill = f"已连接 {peers}", f"GDB 已连接 · {port}"
            else:
                where, pill = f"监听端口 {port}，等待 GDB 连接", f"GDB 服务 · {port}"
            self.gdb_banner.show_message(
                "warning",
                "GDB 服务正在使用目标",
                f"{where}。烧录、读写内存、运行控制、RTT 采集和变量采样暂不可用，在设备页停止 GDB 服务后恢复；"
                "比对文件、打开快照等不访问目标的功能不受影响。",
                action=("前往设备页", lambda: self._navigate(PAGES.index("device"))),
            )
            self.gdb_pill.set_state(pill, "success" if clients else "accent")
        else:
            self.gdb_banner.hide()
        self._sync_gdb_banner()
        self.gdb_pill.setVisible(self.gdb_owned)
        self._update_enabled()

    def _debug_event(self, event: dict) -> None:
        kind = event.get("event")
        if kind == "gdb_state":
            reason = event.get("reason")
            self._apply_gdb(event)
            clients = event.get("clients") or []
            if reason == "client_attached":
                peer = clients[-1].get("peer") if clients else ""
                self._append_log("INFO", f"GDB 客户端已连接{f'：{peer}' if peer else ''}；目标已暂停")
            elif reason == "client_detached":
                self._append_log("INFO", "GDB 客户端已断开" + ("" if clients else "；目标恢复运行"))
            elif event.get("state") == "error":
                self._append_log("WARNING", f"GDB 服务已结束：{event.get('error') or reason}")
            elif reason in ("disconnect", "transport_error", "process_exit"):
                self._append_log("INFO", "GDB 服务已随连接一起停止")
        elif kind == "openocd_output":
            self.device.console.add_output(event)
        elif kind == "openocd_state":
            state = str(event.get("state") or "")
            self.device.console.set_state(state)
            if state == "exited":
                code = event.get("exit_code")
                self._append_log("ERROR", f"OpenOCD 意外退出（退出码 {code}）；连接已断开")
                for line in (event.get("output") or [])[-10:]:
                    self._append_log("DEBUG", str(line.get("text", line) if isinstance(line, dict) else line))

    def _openocd_command(self, command: str) -> None:
        if self._start_flow("openocd_command", "device"):
            self._submit("openocd_command", {"command": command})
        else:
            self.device.console.append("（后端正忙，命令没有发出）")

    def _on_openocd_command(self, data: dict) -> None:
        self.device.console.command_done(data)
        self._finish(done="OpenOCD 命令已执行" if not data.get("code") else "OpenOCD 命令返回错误")

    def _flash_from_rtt_window(self) -> None:
        """F5 in the terminal's window: flash and keep watching; a problem shows where flashing is set up."""
        if self.program.program_button.isEnabled():
            self._flash()
        if self._flow is None:
            self._navigate(0)
            self.raise_()
            self.activateWindow()

    def _page(self, origin: str):
        return {
            "program": self.program,
            "flow": self.program.flows,  # Its own banner: the program page's sits by the hidden button.
            "memory": self.memory,
            "erase": self.erase,
            "backup": self.backup,
            "compare": self.compare,
            "device": self.device,
            "rtt": self.rtt,
            "watch": self.variables,
            "diagnostics": self.diagnostics,
        }[origin]

    def _toggle_console(self) -> None:
        self._set_console(self.console_panel.isHidden())

    def _set_console(self, visible: bool) -> None:
        if not visible and not self.console_panel.isHidden():
            self._console_height = self.console_panel.height()
        self.console_panel.setVisible(visible)
        self.log_button.setChecked(visible)
        if visible:
            total = sum(self.splitter.sizes()) or self.splitter.height()
            height = max(120, min(self._console_height, total - 260))
            self.splitter.setSizes([max(1, total - height), height])
            self._unseen_errors = 0
            self.error_badge.hide()
            bar = self.console.verticalScrollBar()
            bar.setValue(bar.maximum())

    def _append_log(self, level: str, message: str) -> None:
        self.console.append_entry(datetime.now().strftime("%H:%M:%S.%f")[:-3], level, message)
        if level in {"ERROR", "CRITICAL"} and self.console_panel.isHidden():
            self._unseen_errors += 1
            self.error_badge.setText(str(self._unseen_errors))
            self.error_badge.show()

    def _copy_log(self) -> None:
        QApplication.clipboard().setText(self.console.toPlainText())

    def _clear_log(self) -> None:
        self.console.clear()
        self._unseen_errors = 0
        self.error_badge.hide()

    def _save_log(self) -> None:
        path, _ = QFileDialog.getSaveFileName(
            self, "导出日志", f"daplink-{datetime.now():%Y%m%d-%H%M%S}.log", "日志 (*.log *.txt)"
        )
        if not path:
            return
        try:
            Path(path).write_text(self.console.toPlainText(), encoding="utf-8")
        except OSError as exc:
            self._append_log("ERROR", f"导出日志失败：{exc}")
        else:
            self._append_log("INFO", f"日志已导出：{path}")

    # --- state shown everywhere ---------------------------------------------------------------

    def _worker_free(self) -> bool:
        """Ready for a flow. An RTT send in flight does not count: a flow's command waits for it."""
        return self.client.ready and (not self.client.busy or self._lane)

    def _update_debug_executable(self) -> None:
        """The ELF in the Cortex-Debug snippet: the program page's firmware if it is one, else the terminal's."""
        self.device.debug.set_executable(self.program.path(), self.rtt.elf.text())

    def _update_enabled(self) -> None:
        free = self._flow is None and not self._confirming
        idle = free and self._worker_free()
        connected = self.connected
        capabilities = set(self._device.get("capabilities", [])) if connected else None
        owned = self.gdb_owned  # The GDB client has the target: nothing here may touch it.

        def allowed(capability: str) -> bool:
            # Before connecting the capabilities are unknown; the flow connects and the worker checks.
            return idle and not owned and (capabilities is None or capability in capabilities)

        self.connection.set_inputs_enabled(free and not connected)
        self.connection.refresh_button.setEnabled(idle and not connected)
        self.connection.connect_button.setEnabled(idle)
        image = self._image
        # Several images need a backend that takes them; overlapping images are never written.
        usable = image is not None and not image.get("overlaps")
        several = self.program.multiple() and capabilities is not None and "multi_image" not in capabilities
        self.program.program_button.setEnabled(allowed("program") and usable and not several)
        self.program.verify_button.setEnabled(allowed("verify") and usable and not several)
        self.program.set_inputs_enabled(free, add=capabilities is None or "multi_image" in capabilities)
        self.backup.set_actions(
            backup=allowed("backup"), restore=allowed("restore"), compare=allowed("compare")
        )
        self.compare.set_chip_allowed(allowed("compare"))
        self.memory.read_button.setEnabled(allowed("read"))
        self.memory.write_button.setEnabled(allowed("write"))
        self.memory.set_result_actions_enabled(free)
        self.erase.erase_range_button.setEnabled(allowed("erase_range"))
        self.erase.erase_all_button.setEnabled(allowed("erase_all"))
        self.erase.recover_button.setEnabled(allowed("recover"))
        self.erase.recover_button.setToolTip(
            "仅支持 pyOCD + CMSIS-DAP 和内置 nRF54L15 / nRF54LM20A"
            if capabilities is not None and "recover" not in capabilities
            else "无需先连接 CPU。请先停止 RTT、变量观察和 GDB 服务"
        )
        # Through OpenOCD without a flash bank the Flash cannot be written: say so where it is missed.
        flashless = (
            capabilities is not None
            and "program" not in capabilities
            and self._device.get("backend_id") == "openocd"
        )
        for widget, usual in (
            (self.program.program_button, "擦写、烧录并逐字节校验（F5）"),
            (self.erase.erase_range_button, ""),
            (self.erase.erase_all_button, ""),
        ):
            widget.setToolTip(OPENOCD_NO_FLASH if flashless else usual)
        controls = idle and connected and not owned and "control" in (capabilities or set())
        for control in self.device.controls:
            control.setEnabled(controls)
        self.device.refresh_button.setEnabled(idle and connected and not owned)
        debug = self.device.debug
        self._update_debug_executable()
        if owned:
            debug.set_available(idle, "" if idle else "等待当前任务完成")
        elif not connected:
            debug.set_available(False, "连接目标后才能启动 GDB 服务")
        elif capabilities is not None and "gdb" not in capabilities:
            debug.set_available(False, "当前后端不提供 GDB 服务")
        else:
            debug.set_available(idle, "" if idle else "等待当前任务完成")
        console = connected and "console" in (capabilities or set())
        self.device.console.setVisible(console)
        self.device.console.set_enabled(console and idle)
        self.device.connect_button.setEnabled(idle)
        capturing = bool(self.rtt.snapshot.get("enabled"))
        self.rtt.set_actions(
            start=allowed("rtt") and not capturing,
            stop=idle and capturing,
            pause=idle and capturing,
            resume=idle and capturing,
        )
        self.rtt.set_keep_allowed(idle)
        self.serial.set_keep_allowed(self.client.ready)  # serial_record does not wait for other commands.
        self.rtt.target_button.setEnabled(controls)
        self.variables.set_supported(capabilities is None or "watch" in capabilities)
        self.variables.set_actions(start=allowed("watch"), control=idle)
        self.diagnostics.set_supported(
            capabilities is None or "core_snapshot" in capabilities,
            capabilities is None or "read_mmio" in capabilities,
        )
        self.diagnostics.set_actions(snapshot=allowed("core_snapshot"), read=allowed("read_mmio"))
        if not self.client.ready:
            why = "后端未就绪"
        elif owned:
            why = "GDB 服务正在使用目标：在设备页停止 GDB 服务后才能运行"
        elif not idle:
            why = "等待当前任务完成"
        else:
            why = ""
        self.program.flows.set_run_allowed(idle and not owned and self.client.ready, why)
        self.load_action.setEnabled(free and not connected)
        self._refresh_status()
        self._update_task_area()
        self._update_hint()

    def _refresh_status(self) -> None:
        running = self.client.process.state() != QProcess.ProcessState.NotRunning
        if not self.client.ready:
            level, text, tip = ("neutral", "后端启动中…", "") if running else ("danger", "后端已停止", "")
        elif self.client.busy and self._command == "connect":
            level, text, tip = "accent", "正在连接…", ""
        elif self.connected:
            state, level = state_label(self._device.get("state", ""))
            text = f"{self._device.get('target', '目标')} · {state}"
            probe = f"{type_name(self._device.get('probe_type') or 'cmsisdap')} {self._device.get('probe_id', '')}"
            tip = f"探针 {probe}\n{self._device.get('backend', '')}"
        elif self.rtt.snapshot.get("state") == "disconnected":
            auto = (self.rtt.snapshot.get("config") or {}).get("auto_reconnect")
            level, text = "warning", "连接中断 · RTT 等待重连" if auto else "连接中断"
            tip = "RTT 采集发现探针连接中断。" + (
                "正在每秒尝试重连同一探针；也可以在 RTT 页停止采集。"
                if auto
                else "可以在 RTT 页停止采集后重新连接。"
            )
        elif missing := self.connection.missing_probe_id():
            level, text = "warning", "指定探针未找到"
            reason = self.connection.missing_reason()
            tip = (
                f"未找到 {missing}。{reason + chr(10) if reason else ''}"
                "请重新连接它并刷新，或在探针列表中手动选择其它设备。"
            )
        elif refused := self.connection.refused():
            level, text, tip = "warning", "探针不能连接", refused
        elif self.connection.probe_count():
            level, text, tip = "neutral", "未连接", ""
        else:
            notes = self.connection.driver_notes()
            level, text, tip = "warning", "未发现探针", NO_PROBE_HINT + (f"\n{notes}" if notes else "")
        self.connection.set_state(level, text, self.connected, tip)
        backend = "模拟后端" if self.demo else "pyOCD 后端"
        if self.connected and self._device.get("backend_id") == "openocd":
            backend = "模拟后端 · OpenOCD" if self.demo else "OpenOCD 后端"
        status = "就绪" if self.client.ready else "启动中" if running else "已停止"
        self.backend_label.setText(f"{backend} · {status}")
        self.restart_button.setVisible(not self.client.ready and not running)

    def _update_hint(self) -> None:
        image = self._image
        if not self.program.path():
            text = "选择固件后即可烧录。"
        elif image is None:
            failed = self.program.detail.currentIndex() == 1
            text = "固件无法解析，请先处理上方的问题。" if failed else "正在解析固件…"
        elif image.get("overlaps"):
            text = "镜像之间有地址重叠，不能烧录。请移除其中一个，或修改 BIN 的写入地址。"
        elif self.gdb_owned:
            text = "GDB 服务正在使用目标：在设备页停止 GDB 服务后才能烧录。"
        elif self.connected and "program" not in (self._device.get("capabilities") or []):
            text = (
                "当前通过 OpenOCD 连接，它的目标配置没有覆盖 Flash 的 flash bank，不能烧录。"
                "请在连接设置中改用 pyOCD 后端，或使用带 flash bank 的目标配置。"
                if self._device.get("backend_id") == "openocd"
                else "当前后端不支持烧录。"
            )
        elif not self.client.ready:
            text = "后端未就绪，请稍候；如果已停止，可以在状态栏重启后端。"
        else:
            after = "校验后复位运行" if self.program.run_after.isChecked() else "校验后保持暂停"
            images = len(image.get("images") or [])
            what = f"{images} 个镜像" if images > 1 else f"{len(image['segments'])} 段"
            work = f"写入 {what}共 {human_size(image['size'])}，{after}"
            if self.connected:
                text = f"将向 {self._device.get('target', '目标')} {work}。按 F5 开始。"
            elif self.connection.missing_probe_id():
                text = "指定探针未连接。请重新连接并刷新，或手动选择其它探针；不会自动切换设备。"
            elif self.connection.refused():
                text = "所选探针当前不能连接，原因见状态栏。处理后刷新探针列表，或选择其它探针。"
            elif self.connection.probe_count():
                config = self.connection.raw_config()
                text = f"将自动连接 {config['target']}（{frequency_text(config['frequency'])}），{work}。按 F5 开始。"
            else:
                text = "未发现探针。接好探针后按 F5，会先重新查找探针。"
        self.program.set_hint(text)

    def _update_task_area(self) -> None:
        active = self._flow is not None or (self.client.busy and not self._lane)
        # A flash shows its own progress above the button; repeat it here only on other pages.
        inline = self._flow is not None and self._flow.origin == "program" and self.pages.currentIndex() == 0
        for widget in (self.task_progress, self.task_time, self.task_cancel):
            widget.setVisible(active and not inline)
        self.task_cancel.setEnabled(
            active
            and self._command != "recover"
            and not (self._flow and (self._flow.cancelled or self._flow.local))
        )
        if active:
            self._done_timer.stop()
        self.task_label.setVisible(not inline and (active or bool(self.task_label.text())))

    def _set_phase(self, text: str, value: int | None) -> None:
        self.task_label.setText(text)
        if value is None:
            self.task_progress.setRange(0, 0)
        else:
            self.task_progress.setRange(0, 100)
            self.task_progress.setValue(value)
        if self._flow and self._flow.origin == "program":
            self.program.set_progress(text, value)

    def _show_done(self, text: str) -> None:
        self.task_label.setText(text)
        self._done_timer.start()
        self._update_task_area()

    def _clear_done(self) -> None:
        if self._flow is None and (not self.client.busy or self._lane):
            self.task_label.setText("")
            self._update_task_area()

    def _tick_elapsed(self) -> None:
        if self._flow is None:
            return
        seconds = self._flow.seconds()
        self.task_time.setText(f"{seconds:.1f} s")
        if self._flow.origin == "program":
            self.program.set_elapsed(seconds)

    # --- flows --------------------------------------------------------------------------------

    def _start_flow(self, kind: str, origin: str) -> Flow | None:
        if self._flow is not None or self._confirming or not self._worker_free():
            return None
        self._flow = Flow(kind, origin)
        self._flow.timer.start()
        self._page(origin).clear_banner()
        if origin == "program":
            self.program.set_busy(True)
        self.task_time.setText("0.0 s")
        self._tick.start()
        self._update_enabled()
        return self._flow

    def _finish(
        self, level: str | None = None, title: str = "", body: str = "", done: str = "", action=None
    ) -> None:
        """``action``: ``(text, callback)`` for a button on the result, such as opening the differences."""
        flow, self._flow = self._flow, None
        self._tick.stop()
        self._read_job = None
        if flow is None:
            return
        if flow.kind == "flow_run" and self.program.flows.running:
            self.program.flows.run_finished(None)  # It never started: connecting or checking failed.
        if flow.origin == "program":
            self.program.set_busy(False)
        if flow.origin == "compare":
            self.compare.set_busy(False)
        if level:
            self._page(flow.origin).show_banner(level, title, body, *([action] if action else []))
        self._show_done(f"{done or title or '完成'} · {flow.seconds():.1f} s")
        self._update_enabled()
        self._rtt_pump()  # RTT sends waited for this flow.

    def _with_connection(self, then: Callable[[], None]) -> None:
        """Run ``then`` once connected, finding the probe and connecting first if needed."""
        if self.connected:
            then()
            return
        self._flow.then = then
        if self.connection.probe_count():
            self._connect_now()
        else:
            self._submit("discover", self.connection.discover_params())

    def _connect_now(self) -> None:
        try:
            params = self.connection.connect_params()
        except ToolError as exc:
            self._finish("error", "无法连接", str(exc))
            return
        if self._flow is not None and self._flow.attach and params["connect_mode"] != "attach":
            params["connect_mode"] = "attach"
            what = ATTACH_PURPOSES.get(self._flow.kind, "RTT 采集")
            self._append_log("INFO", f"{what}以附加方式连接：不复位、不暂停目标（连接设置不变）")
        self._submit("connect", params)

    def _submit(self, command: str, params: dict | None = None) -> bool:
        self._command = command
        if self._lane and self._flow is not None:
            # An RTT send is in flight; it takes milliseconds. Run this command right after it.
            self._deferred = (command, params or {})
            self._set_phase(PHASES.get(command, "执行中…"), None)
            self._update_enabled()
            return True
        if not self.client.submit(command, params or {}):
            if self._flow is not None:
                self._finish("error", "后端未就绪", "后端正忙或已经停止，请稍后重试。")
            return False
        kind = self._flow.kind if self._flow else ""
        if command == "prepare":
            phase = PREPARE_PHASES.get(kind, "检查擦除范围…")
        elif command == "execute":
            phase = EXECUTE_PHASES.get((self._plan or {}).get("kind", ""), "执行中…")
        else:
            phase = PHASES.get(command, "执行中…")
        self._set_phase(phase, None)
        self._append_log("DEBUG", f"→ {command}")
        self._update_enabled()
        return True

    def _cancel(self) -> None:
        if self._command == "recover" and self._flow and self._flow.kind == "recover":
            return
        if self._flow is None and (not self.client.busy or self._lane):
            return
        if self._flow is not None and self._flow.local and not self.client.busy:
            return  # Files are being written or compared; that finishes in moments.
        if self._flow is not None:
            self._flow.cancelled = True
        if self.client.busy and not self._lane:  # A waiting command is dropped when the send returns.
            self.client.cancel()
        self._set_phase("正在取消…", None)
        self.program.cancel_button.setEnabled(False)
        self._update_task_area()

    def _flash(self) -> None:
        if not self.program.program_button.isEnabled():
            return
        try:
            params = self.program.params()
        except ToolError as exc:
            self.program.show_banner("error", "无法烧录", str(exc))
            return
        if self._start_flow("program", "program"):
            self._with_connection(lambda: self._submit("prepare", params))

    def _flash_shortcut(self) -> None:
        if self._current_page() == "program" and self.program.mode == 1:
            if self.program.flows.run_button.isEnabled():
                self.program.flows._run()  # F5 runs what the page shows: the current flow.
            return
        if self._current_page() in ("rtt", "watch") and self.program.program_button.isEnabled():
            self._flash()  # Stay on the terminal or the variables to watch the new firmware start.
            return
        self._navigate(0)
        self._flash()

    def _open_shortcut(self) -> None:
        self._navigate(0)
        if self._flow is None:
            self.program.choose_file()

    def _verify(self) -> None:
        try:
            params = self.program.params()
        except ToolError as exc:
            self.program.show_banner("error", "无法校验", str(exc))
            return
        if self._start_flow("verify", "program"):
            self._with_connection(lambda: self._submit("verify", params))

    def _read(self) -> None:
        try:
            params = self.memory.read_params()
        except ToolError as exc:
            self.memory.show_banner("error", "读取参数无效", str(exc))
            return
        if self._start_flow("read", "memory"):
            self._with_connection(lambda: self._submit("read", params))

    def _write(self) -> None:
        try:
            params = self.memory.write_params()
        except ToolError as exc:
            self.memory.show_banner("error", "写入参数无效", str(exc))
            return
        if self._start_flow("write", "memory"):
            self._with_connection(lambda: self._submit("prepare", params))

    def _erase_range(self) -> None:
        try:
            params = self.erase.range_params()
        except ToolError as exc:
            self.erase.show_banner("error", "擦除范围无效", str(exc))
            return
        if self._start_flow("erase_range", "erase"):
            self._with_connection(lambda: self._submit("prepare", params))

    def _erase_all(self) -> None:
        if self._start_flow("erase_all", "erase"):
            self._with_connection(lambda: self._submit("prepare", {"kind": "erase_all"}))

    def _recover(self) -> None:
        # A locked core may refuse a normal connection. Only select the probe here.
        try:
            config = self.connection.config()
            recovery_target(config)
        except ToolError as exc:
            self.erase.show_banner("error", "无法执行 Recover", str(exc))
            return
        if self._start_flow("recover", "erase"):
            self._submit("prepare", {"kind": "recover", "connection": config.to_dict()})

    # backups

    def _session(self) -> dict:
        """Who read the target: for backup descriptions and the chip side of a comparison."""
        device = self._device
        return {
            "target": {"id": self.connection.raw_config()["target"], "name": device.get("target", "")},
            "probe": {
                "backend": device.get("backend_id") or "pyocd",
                "probe_type": device.get("probe_type") or "cmsisdap",
                "probe_id": device.get("probe_id", ""),
            },
            "frequency": device.get("frequency"),
            "read_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        }

    def _backup(self) -> None:
        try:
            request = self.backup.backup_request()
        except ToolError as exc:
            self.backup.show_banner("error", "无法备份", str(exc))
            return
        flow = self._start_flow("backup", "backup")
        if flow:
            flow.data = {**request, "folder": self.backup.folder()}
            self._with_connection(lambda: self._read_for_backup(flow))

    def _read_for_backup(self, flow: Flow) -> None:
        regions = list(self._device.get("regions", []))
        try:
            pieces = plan_ranges(flow.data["ranges"], regions)
        except ToolError as exc:
            self._finish("error", "备份范围无效", str(exc))
            return
        self._read_job = {"kind": "backup", "pieces": pieces, "regions": regions, **flow.data}
        spans = [{"address": piece["address"], "length": piece["length"]} for piece in pieces]
        self._submit("read_ranges", {"ranges": spans, "halt": flow.data["halt"]})

    def _save_backup(self, flow: Flow, job: dict, result: dict) -> None:
        flow.local = True
        self._set_phase("写入备份文件…", None)
        self._update_task_area()
        self.storage.run(
            save_backup,
            job["folder"],
            result,
            job,
            self._session(),
            done=lambda summary: self._backup_saved(flow, summary, result.get("warning", "")),
            failed=lambda message, _code: self._flow is flow and self._finish("error", "备份失败", message),
        )

    def _backup_saved(self, flow: Flow, summary: dict, warning: str) -> None:
        if self._flow is not flow:
            return
        ranges = summary["ranges"]
        text = f"{summary['name']} · {len(ranges)} 段 · {human_size(summary['size'])}"
        self._append_log("SUCCESS", f"备份完成：{text} → {summary['path']}")
        files = len(summary["data_files"])
        kind = DATA_FORMAT_NAMES.get(summary["format"], summary["format"])
        saved = f"{files} 个 {kind} 文件和描述文件" if files > 1 else f"{kind} 文件和描述文件"
        body = f"{text}\n{saved}已保存到 {Path(summary['path']).parent}，写出后已重新读取核对。"
        if warning:
            body += f"\n{warning}"
        self._finish(
            "warning" if warning else "success",
            "备份完成",
            body,
            action=("打开目录", self.backup._open_folder),
        )
        self._scan_backups(select=summary["path"])

    def _scan_backups(self, select: str = "") -> None:
        folder = self.backup.folder()
        if not folder:
            return
        self.backup.show_scanning()

        def listed(entries: list) -> None:
            if folder == self.backup.folder():
                self.backup.show_list(entries)
                if select:
                    self.backup.select(select)

        def failed(message: str, _code: str) -> None:
            if folder == self.backup.folder():
                self.backup.show_list([])
                self.backup.show_banner("error", "无法读取备份目录", message)

        self.storage.run(list_backups, folder, done=listed, failed=failed)

    def _check_backup(self, path: str) -> None:
        if not path:
            return
        self.storage.run(
            check_backup,
            path,
            done=lambda summary: self.backup.selected_path() == path and self.backup.show_backup(summary),
            failed=lambda message, _code: (
                self.backup.selected_path() == path and self.backup.show_backup_error(message)
            ),
        )

    def _restore_backup(self) -> None:
        try:
            params = self.backup.restore_params()
        except ToolError as exc:
            self.backup.show_banner("error", "无法恢复", str(exc))
            return
        flow = self._start_flow("restore", "backup")
        if flow:
            flow.data = params
            self._with_connection(lambda: self._submit("prepare", params))

    def _compare_backup(self) -> None:
        loaded = self.backup.loaded()
        if loaded:
            self._compare_against_chip({"kind": "backup", "path": loaded["path"]})

    # comparisons

    def _compare_against_chip(self, side: dict) -> None:
        """A against the chip: from a failed verification or from a backup."""
        if self._flow is not None or self._confirming:
            return
        if side["kind"] == "backup":
            self.compare.left.set_backup(side["path"])
        else:
            self.compare.left.set_file(side["path"], side.get("base_address"))
        self.compare.right.set_kind("chip")
        self._navigate(PAGES.index("compare"))
        self._compare()

    def _compare(self) -> None:
        try:
            request = self.compare.request()
        except ToolError as exc:
            self.compare.show_banner("error", "无法比对", str(exc))
            return
        left, right, gap = request["left"], request["right"], request["merge_gap"]
        chip_left = left["kind"] == "chip"
        if not chip_left and right["kind"] != "chip":
            if not self.compare.compare_button.isEnabled():
                return
            self.compare.clear_banner()
            self.compare.set_busy(True)
            self.comparer.run(
                compare_files,
                left,
                right,
                gap,
                done=self._compared,
                failed=lambda message, _code: self.compare.show_failure("无法比对", message),
            )
            return
        flow = self._start_flow("compare", "compare")
        if flow is None:
            return
        flow.local = True
        flow.data = request
        self.compare.set_busy(True, "正在加载另一侧…")
        self._set_phase("加载比对文件…", None)
        self._update_task_area()
        self.comparer.run(
            load_side,
            right if chip_left else left,
            done=lambda source: self._read_for_compare(flow, source),
            failed=lambda message, _code: self._flow is flow and self._finish("error", "无法比对", message),
        )

    def _read_for_compare(self, flow: Flow, source) -> None:
        if self._flow is not flow:
            return
        if flow.cancelled:
            self._finish("warning", "已取消", "没有读取芯片。")
            return
        spans = [{"address": segment.address, "length": len(segment.data)} for segment in source.segments]
        if len(spans) > MAX_READ_RANGES:
            self._finish(
                "error",
                "无法比对",
                f"{source.name} 有 {len(spans)} 个地址段，超过一次读取的上限 {MAX_READ_RANGES} 段。",
            )
            return
        request = flow.data
        chip_left = request["left"]["kind"] == "chip"
        halt = (request["left"] if chip_left else request["right"])["halt"]
        flow.local = False
        self.compare.set_busy(True, "正在读取芯片…")
        self._update_task_area()
        self._read_job = {
            "kind": "compare",
            "source": source,
            "chip_left": chip_left,
            "gap": request["merge_gap"],
        }
        self._with_connection(lambda: self._submit("read_ranges", {"ranges": spans, "halt": halt}))

    def _compare_read(self, flow: Flow, job: dict, result: dict) -> None:
        flow.local = True
        self.compare.set_busy(True, "正在比对…")
        self._set_phase("比对中…", None)
        self._update_task_area()

        def done(comparison) -> None:
            if self._flow is not flow:
                return
            self._compared(comparison)
            warning = result.get("warning", "")
            if warning:
                self._finish("warning", "比对完成，但目标没有恢复运行", warning)
            else:
                self._finish(done="比对完成")

        self.comparer.run(
            compare_chip,
            job["source"],
            job["chip_left"],
            result,
            self._session(),
            job["gap"],
            done=done,
            failed=lambda message, _code: self._flow is flow and self._finish("error", "比对失败", message),
        )

    def _compared(self, comparison) -> None:
        self.compare.set_busy(False)
        self.compare.clear_banner()
        self.compare.show_result(comparison)
        left, right = comparison.left.name, comparison.right.name
        self._append_log(
            "SUCCESS" if comparison.equal else "INFO", f"比对 {left} 与 {right}：{comparison.result_text()}"
        )

    def _export_report(self) -> None:
        result = self.compare.result()
        if result is None:
            return
        start = str(Path(self.backup.folder() or ".") / report_name())
        path, _ = QFileDialog.getSaveFileName(self, "导出比对报告", start, "文本报告 (*.txt);;所有文件 (*)")
        if not path:
            return
        path = native_path(path)

        def write() -> str:
            Path(path).parent.mkdir(parents=True, exist_ok=True)
            result.write_report(path)
            return path

        def written(_path: str) -> None:
            self._append_log("INFO", f"已导出比对报告：{path}")
            self.compare.show_banner("success", "报告已导出", path)

        self.comparer.run(
            write,
            done=written,
            failed=lambda message, _code: self.compare.show_banner("error", "导出报告失败", message),
        )

    def _connect_clicked(self) -> None:
        if self._start_flow("connect", self._current_page()):
            self._with_connection(lambda: self._finish(done="已连接"))

    def _disconnect(self) -> None:
        if not self.confirm_gdb_clients("断开连接"):
            return
        if self._start_flow("disconnect", self._current_page()):
            self._submit("disconnect")

    def _refresh_probes(self) -> None:
        if self._start_flow("discover", self._current_page()):
            self._submit("discover", self.connection.discover_params())

    def _refresh_info(self) -> None:
        if self._start_flow("info", "device"):
            self._submit("info")

    def _control(self, action: str, origin: str = "device") -> None:
        if self._start_flow("control", origin):
            self._submit("control", {"action": action})

    def _restart_backend(self) -> None:
        self._append_log("INFO", "正在重启后端…")
        self.client.start()
        self._update_enabled()

    # --- worker events ------------------------------------------------------------------------

    def _ready_changed(self, ready: bool) -> None:
        self.serial.set_worker_ready(ready)
        if ready:
            self._append_log("INFO", "后端已就绪")
            self._submit("discover", self.connection.discover_params())
            self._serial_refresh()
        else:
            self._append_log("WARNING", "后端已停止。可以在状态栏点击「重启后端」。")
            # Capture ended with the process; its stream and unsent bytes are stale now.
            self._lane, self._lane_item = False, None
            self._drop_sends("后端已停止")
            self.rtt.worker_stopped()
            self.serial.worker_stopped()
            self._serial_listed = False
            if self._gdb.get("owner") == "gdb" or self._gdb.get("state") != "stopped":
                self._apply_gdb({"state": "stopped", "owner": "tool", "reason": "worker_exit"})
            self._update_rtt_pill()
            self.variables.worker_stopped()
            self._update_watch_pill()
            if self._deferred is not None:
                self._deferred = None
                self._finish("error", "后端已停止", "命令没有执行。可以在状态栏重启后端后重试。")
        self._update_enabled()

    def _busy_changed(self, busy: bool) -> None:
        self._update_enabled()
        if not busy and self._sends and not self._send_timer.isActive():
            self._send_timer.start(0)  # After the result is handled; a send result sets its own delay.

    def _connection_changed(self, connected: bool) -> None:
        if connected == self.connected:
            return
        self.connected = connected
        if not connected:
            self._device = {}
            self.device.show_disconnected()
            self._apply_known_regions()
            self.rtt.set_target(False, "")
            self.variables.set_device({})
            self.diagnostics.set_device({})
        self._update_enabled()

    def _progress(self, phase: str, value: int) -> None:
        flow = self._flow
        if flow and flow.kind in WEIGHTED_FLOWS and phase in PROGRAM_WEIGHTS:
            start, span = PROGRAM_WEIGHTS[phase]
            value = start + value * span // 100
        self._set_phase(phase, value)

    def _result(self, command: str, data: dict) -> None:
        flow = self._flow
        if flow is not None and flow.kind == "gdb_start" and command in ("rtt_stop", "watch_stop"):
            # Stopped first so that the GDB service can have the target; the start comes next.
            if command == "rtt_stop":
                self._apply_rtt_snapshot(data)
                self._append_log("INFO", "RTT 采集已停止：GDB 服务需要独占目标")
            else:
                self.variables.apply_status(data)
                self._update_watch_pill()
                self._append_log("INFO", "变量采样已停止：GDB 服务需要独占目标")
            self._gdb_next()
            self._update_enabled()
            return
        handlers = {
            "discover": self._on_discover,
            "connect": self._on_connect,
            "disconnect": self._on_disconnect,
            "info": self._on_info,
            "prepare": self._on_prepare,
            "discard": self._on_discard,
            "execute": self._on_execute,
            "recover": self._on_recover,
            "verify": self._on_verify,
            "read": self._on_read,
            "read_ranges": self._on_read_ranges,
            "control": self._on_control,
            "rtt_send": self._on_rtt_send,
            "core_snapshot": self._on_core_snapshot,
            "read_mmio": self._on_read_mmio,
            "gdb_start": lambda data: self._on_gdb("gdb_start", data),
            "gdb_stop": lambda data: self._on_gdb("gdb_stop", data),
            "gdb_status": self._apply_gdb,
            "openocd_command": self._on_openocd_command,
            "flow_run": self._on_flow_run,
        }
        handler = handlers.get(command)
        if handler:
            handler(data)
        elif command in RTT_DONE:
            self._on_rtt_command(command, data)
        elif command in WATCH_DONE:
            self._on_watch_command(command, data)
        self._update_enabled()

    def _on_discover(self, data: dict) -> None:
        discovery = parse_discovery(data)
        self.connection.set_discovery(discovery)
        self._sync_serial_probe()
        self._serial_refresh()  # Ports of the probes found are marked (same USB serial number).
        found = f"发现 {discovery.summary()}" if discovery.probes else "未发现探针"
        problems = discovery.problems()
        seen = (found, tuple(driver.text() for driver in problems), discovery.typed)
        if seen != self._discovery_seen:  # Say it once, not after every refresh.
            self._discovery_seen = seen
            self._append_log("INFO" if discovery.probes else "WARNING", found)
            for driver in problems:
                # Without a J-Link the missing SEGGER library is normal; a driver that broke is not.
                self._append_log("INFO" if driver.state == "missing_dependency" else "WARNING", driver.text())
            if not discovery.typed:
                self._append_log("INFO", "当前后端不区分探针类型，只能连接 CMSIS-DAP")
        hint = NO_PROBE_HINT + "".join(f"\n{driver.text()}" for driver in problems)
        quiet, self._quiet_discover = self._quiet_discover, False
        flow = self._flow
        if flow is None:  # The automatic search when the backend starts, or after a failed connection.
            if not quiet:
                self._show_done(found)
            return
        if flow.then is not None:
            if flow.cancelled:
                self._finish("warning", "已取消", "没有执行任何操作。")
            elif discovery.probes:
                self._connect_now()
            else:
                self._finish("error", "未发现探针", hint)
        elif discovery.probes:
            self._finish(done=found)
        else:
            self._finish("warning", "未发现探针", hint)

    def _on_connect(self, data: dict) -> None:
        self._set_device(data)
        state, _ = state_label(data.get("state", ""))
        probe = f"{type_name(data.get('probe_type') or 'cmsisdap')} {data.get('probe_id', '')}".rstrip()
        self._append_log(
            "INFO", f"已连接 {data.get('target', '')} · {probe} · {data.get('backend', '')} · {state}"
        )
        if data.get("backend_id") == "openocd" and "program" not in (data.get("capabilities") or []):
            self._append_log("INFO", OPENOCD_NO_FLASH)
        flow = self._flow
        if flow is None:
            return
        then, flow.then = flow.then, None
        if flow.cancelled:
            self._finish("warning", "已取消", "目标已连接，没有执行后续操作。")
        elif then is not None:
            then()
        else:
            self._finish(done="已连接")

    def _on_disconnect(self, data: dict) -> None:
        self._append_log("INFO", "已断开目标，探针已释放")
        self._finish(done="已断开")

    def _on_info(self, data: dict) -> None:
        self._set_device(data)
        self._finish(done="状态已刷新")

    def _on_prepare(self, plan: dict) -> None:
        self._plan = plan
        flow = self._flow
        if flow is None:
            return
        for warning in plan.get("warnings") or []:
            self._append_log("WARNING", warning.get("message", ""))
        if flow.cancelled:
            self._submit("discard")
        elif plan["kind"] == "program":
            self._append_log(
                "INFO", f"固件检查通过：{plan['name']}，{len(plan['segments'])} 段，{plan['size']:,} 字节"
            )
            self._submit("execute", {"token": plan["token"]})
        else:
            # Leave the worker's signal handler before opening a modal dialog.
            self._confirming = True
            QTimer.singleShot(0, lambda: self._confirm(flow, plan))

    def _confirm(self, flow: Flow, plan: dict) -> None:
        try:
            confirmed = self.confirm_plan(plan)
        finally:
            self._confirming = False
        if self._flow is not flow:
            return
        if confirmed and not flow.cancelled and flow.kind == plan["kind"] == "recover":
            self._submit("recover", {"token": plan["token"], "confirmation": RECOVER_CONFIRMATION})
        elif confirmed and not flow.cancelled and "recover" not in (flow.kind, plan["kind"]):
            self._submit("execute", {"token": plan["token"]})
        else:
            self._append_log("INFO", "已放弃操作，没有写入或擦除任何数据")
            self._submit("discard")

    def confirm_plan(self, plan: dict) -> bool:
        """Review the real, aligned ranges, not only what was typed."""
        return PlanDialog(plan, self._device, self.demo, self).exec() == QDialog.DialogCode.Accepted

    def _on_discard(self, data: dict) -> None:
        flow = self._flow
        if flow is not None and flow.cancelled:
            self._finish("warning", "已取消", "没有写入或擦除任何数据。")
        else:
            self._finish(done="已放弃，没有写入")

    def _on_recover(self, data: dict) -> None:
        body = f"主 RRAM 已读回查空 {data['verified_bytes']:,} 字节，已断开连接。可重新连接并烧录。"
        self._append_log("SUCCESS", f"Recover 完成：{body}")
        self._finish("success", "Recover 完成", body)

    def _on_execute(self, data: dict) -> None:
        plan = self._plan or {}
        kind = plan.get("kind", "")
        if data.get("warning"):
            self._set_state("状态待确认")
        elif data.get("state"):
            self._set_state(data["state"])
        elif kind == "program":
            self._set_state("状态待确认")
        seconds = self._flow.seconds() if self._flow else 0.0
        level = "warning" if data.get("warning") else "success"
        if kind in {"program", "restore"}:
            if kind == "program":
                self._last_flash = {
                    "sha256": fingerprint(plan),
                    "name": plan.get("name", ""),
                    "time": datetime.now().isoformat(timespec="seconds"),
                    "target": self._device.get("target", ""),
                }
                self._update_file_state()
            done = "烧录" if kind == "program" else "恢复"
            title = f"{done}完成，校验通过"
            after, doubtful = after_text(plan, data)
            if doubtful:
                level = "warning"
                title = f"{done}校验通过，运行状态需确认"
            body = (
                f"{plan.get('name', '')} · {len(plan.get('segments', []))} 段 · "
                f"{human_size(plan.get('size', 0))} · 用时 {seconds:.1f} s · {after}"
            )
        elif kind == "write":
            first = plan.get("segments", [{}])[0]
            title = "写入完成，校验通过"
            body = f"{range_text(first.get('address', 0), plan.get('size', 1))} · {plan.get('size', 0):,} 字节 · 目标保持暂停"
        else:
            title = "擦除完成"
            body = f"已擦除并读回查空 {human_size(plan.get('erase_bytes', 0))} · 目标保持暂停"
        if data.get("warning"):
            title, body = "校验通过，但复位后的状态未确认", data.get("message", "")
        self._append_log("SUCCESS" if level == "success" else "WARNING", f"{title}：{body}")
        self._finish(level, title, body)

    def _on_verify(self, data: dict) -> None:
        body = f"目标内容与 {data['name']} 逐字节一致：{len(data['segments'])} 段，{human_size(data['size'])}"
        self._append_log("SUCCESS", f"校验通过：{data['name']}")
        self._finish("success", "校验通过", body)

    def _on_read(self, data: dict) -> None:
        raw = base64.b64decode(data["data"], validate=True)
        self.memory.show_data(data["address"], raw, data["sha256"])
        self._append_log("INFO", f"读取 {range_text(data['address'], len(raw))}，{len(raw):,} 字节")
        self._finish(done=f"读取完成 · {human_size(len(raw))}")

    def _on_read_ranges(self, data: dict) -> None:
        flow, job = self._flow, self._read_job
        self._read_job = None
        if flow is None or job is None:
            return
        total = sum(item["length"] for item in data.get("ranges", []))
        self._append_log("INFO", f"读取 {len(data.get('ranges', []))} 段，{total:,} 字节")
        if data.get("warning"):
            self._append_log("WARNING", data["warning"])
        if flow.cancelled:
            self._finish("warning", "已取消", "读取已完成，没有保存或比对。")
        elif job["kind"] == "backup":
            self._save_backup(flow, job, data)
        else:
            self._compare_read(flow, job, data)

    def _on_control(self, data: dict) -> None:
        state = data.get("state", "")
        self._set_state(state)
        text = CONTROL_TEXT.get(data.get("action", ""), "操作")
        self._append_log("INFO", f"{text}完成，目标{state_label(state)[0]}")
        self._finish(done=f"{text}完成")

    def _error_detail(self, command: str, event: dict) -> None:
        self._error = command, event  # ``failed`` for the same error follows at once.

    def _refresh_quietly(self) -> None:
        if self._flow is None and self.client.ready and not self.client.busy:
            self._quiet_discover = True  # The failure just shown stays the last word in the status bar.
            self._submit("discover", self.connection.discover_params())

    def _failed(self, command: str, message: str, cancelled: bool) -> None:
        detail, self._error = self._error, None
        code = detail[1].get("code") if detail and detail[0] == command else None
        if command == "connect" and code in STALE_PROBES:
            QTimer.singleShot(0, self._refresh_quietly)  # After this failure has finished its flow.
        if command in {"execute", "control"}:
            self._set_state("状态待确认")
        if command == "rtt_record":
            self.rtt.keep_done()  # The switch goes back to what the files are.
        if command == "watch_start":
            self.variables.start_failed()
        self._append_log("WARNING" if cancelled else "ERROR", message)
        if command == "rtt_send":
            self._rtt_send_failed(message)
            return
        if self._flow is None:
            if command == "discover":
                self._page(self._current_page()).show_banner("error", FAILURES[command], message)
            self._show_done(FAILURES.get(command, "操作失败"))
            self._update_enabled()
            return
        if cancelled:
            title = "已取消"
        elif command == "execute":
            title = EXECUTE_FAILURES.get((self._plan or {}).get("kind", ""), "执行失败")
        elif command == "connect" and code in PROBE_FAILURES:
            title = PROBE_FAILURES[code]
        elif command == "read_ranges" and self._flow.kind == "backup":
            title = "备份失败"
        else:
            title = FAILURES.get(command, "操作失败")
        if self._flow.origin != "rtt" and self.rtt.snapshot.get("reason") == "operation_failed":
            # Capture stays paused because of this; the reason belongs next to the log it interrupted.
            self.rtt.note(f"{title}：{message}", "warning" if cancelled else "error")
        action = None
        if code == "VERIFY_MISMATCH" and not cancelled:
            side = self._mismatch_side(command, (detail[1].get("details") or {}) if detail else {})
            if side is not None:
                action = ("查看差异", lambda: self._compare_against_chip(side))
        self._finish("warning" if cancelled else "error", title, message, action=action)

    def _mismatch_side(self, command: str, details: dict) -> dict | None:
        """What a failed verification compared against the chip, for the compare page."""
        kind = (self._plan or {}).get("kind") if command == "execute" else self._flow.kind
        if kind == "restore":
            path = self._flow.data.get("path")
            return {"kind": "backup", "path": path} if path else None
        if kind not in {"program", "verify"}:
            return None
        try:
            specs = self.program.image_specs()
        except ToolError:
            return None
        index = 0
        address = details.get("address")
        for segment in (self._image or {}).get("segments", []) if isinstance(address, int) else ():
            if segment["address"] <= address < segment["address"] + segment["length"]:
                index = segment.get("image", 0)
        return {"kind": "file", **specs[min(index, len(specs) - 1)]}

    # --- RTT ----------------------------------------------------------------------------------

    def _rtt_start(self) -> None:
        if not self.rtt.start_button.isEnabled():
            return
        try:
            params = self.rtt.start_params()
        except ToolError as exc:
            self.rtt.show_banner("error", "无法开始采集", str(exc))
            return
        flow = self._start_flow("rtt_start", "rtt")
        if flow:
            flow.attach = True  # Capturing must not reset or halt firmware that is already running.
            self._with_connection(lambda: self._submit("rtt_start", params))

    def _rtt_command(self, command: str) -> None:
        if self._start_flow(command, "rtt"):
            self._submit(command)

    def _rtt_keep(self, keep: bool) -> None:
        """Keep or drop the log files of the capture in view; the worker renames them."""
        if self._start_flow("rtt_record", "rtt"):
            self._submit("rtt_record", {"keep": keep})
        else:
            self.rtt.keep_done()

    def _on_rtt_command(self, command: str, data: dict) -> None:
        if command == "rtt_record":
            self.rtt.keep_done()  # Before the snapshot, so the switch shows the worker's answer.
        self._apply_rtt_snapshot(data)
        done = RTT_DONE[command]
        folder = native_path(str(data.get("record_path") or ""))
        if command == "rtt_start":
            where = f"；日志写入 {folder}" if folder else "；不写日志文件"
            self._append_log("INFO", f"开始 RTT 采集：{locate_text(data.get('config'))}{where}")
        elif command == "rtt_stop":
            kept = "已保存" if data.get("record_keep", True) else "未保存，下次开始采集或退出时删除"
            where = f"；日志在 {folder}（{kept}）" if data.get("record_files") else ""
            self._append_log("INFO", f"RTT 采集已停止{where}")
        elif command == "rtt_record":
            if data.get("record_keep"):
                done = "日志将保存"
                self._append_log("INFO", f"RTT 日志将保存在 {folder}")
            else:
                done = "日志不保存"
                self._append_log("INFO", "RTT 日志改为不保存：下次开始采集或退出程序时删除")
        self._finish(done=done)

    def _rtt_event(self, event: dict) -> None:
        kind = event.get("event")
        stream = event.get("stream_id")
        if kind in ("rtt_state", "rtt_channels"):
            self._apply_rtt_snapshot(event)
        elif stream and stream != self.rtt.snapshot.get("stream_id"):
            return  # Left over from a capture that has ended.
        elif kind == "rtt_connection":
            self._rtt_connection(event)
        elif kind == "rtt_record":  # Log files created, renamed, grown, closed or removed.
            self._apply_rtt_snapshot(event)
        else:
            self.rtt.handle_event(event)

    def _apply_rtt_snapshot(self, snapshot: dict) -> None:
        self.rtt.set_snapshot(snapshot)
        if self._sends and (
            not snapshot.get("enabled") or self._sends[0].stream != snapshot.get("stream_id")
        ):
            self._drop_sends("采集已结束")
        self._update_rtt_pill()
        if snapshot.get("state") == "running":
            self._rtt_pump()
        self._update_enabled()

    def _rtt_connection(self, event: dict) -> None:
        """Capture lost or regained the probe on its own; keep the connection bar truthful."""
        if event.get("connected"):
            device = event.get("device") or {}
            if device:
                self._set_device(device)
            self._connection_changed(True)
            probe = f"{type_name(device.get('probe_type') or 'cmsisdap')} {device.get('probe_id', '')}"
            self._append_log("INFO", f"RTT 已重新连接同一探针 {probe}".rstrip())
        else:
            self._connection_changed(False)
            self._append_log("WARNING", "RTT 采集发现探针连接中断")
        self._refresh_status()

    def _update_rtt_pill(self) -> None:
        snapshot = self.rtt.snapshot
        text, level = RTT_PILLS.get(snapshot.get("state", ""), ("", "neutral"))
        if snapshot.get("enabled") and text:
            self.rtt_pill.set_state(text, level)
            self.rtt_pill.show()
        else:
            self.rtt_pill.hide()

    def _rtt_send(self, channel: int, data: bytes) -> None:
        snapshot = self.rtt.snapshot
        stream, generation = snapshot.get("stream_id") or "", snapshot.get("generation", 0)
        self._sends.append(PendingSend(channel, bytes(data), stream, generation))
        self._sync_pending()
        self._rtt_pump()

    def _sync_pending(self) -> None:
        self.rtt.set_pending(sum(len(item.data) for item in self._sends))

    def _rtt_pump(self) -> None:
        """Write the next queued bytes when no flow needs the worker."""
        if self._closing or self._lane or not self._sends:
            return
        if self._flow is not None or self._confirming or not self.client.ready or self.client.busy:
            return  # Flows go first; _finish comes back here.
        snapshot = self.rtt.snapshot
        if snapshot.get("state") != "running":
            return  # Continues when the control block is found again.
        item = self._sends[0]
        if item.started and item.generation != snapshot.get("generation"):
            # The rest of a half-written command would reach restarted firmware as garbage.
            self._sends.popleft()
            self.rtt.note(
                f"目标重新初始化了 RTT，放弃这次发送尚未写入的 {human_size(len(item.data))}", "warning"
            )
            self._sync_pending()
            self._send_timer.start(0)
            return
        item.generation = snapshot.get("generation", 0)
        self._lane, self._lane_item = True, item
        params = {"channel": item.channel, "data_b64": base64.b64encode(item.data).decode("ascii")}
        if not self.client.submit("rtt_send", params):
            self._lane, self._lane_item = False, None

    def _on_rtt_send(self, data: dict) -> None:
        item, self._lane, self._lane_item = self._lane_item, False, None
        written = int(data.get("written") or 0)
        self.rtt.add_tx(written)
        delay = 0
        if item is not None and self._sends and self._sends[0] is item:
            # A short write: the down buffer is full. Send exactly the rest, never the whole again.
            try:
                item.data = base64.b64decode(data.get("remaining_b64") or "", validate=True)
            except ValueError:
                item.data = item.data[written:]
            item.started = item.started or written > 0
            if data.get("complete") or not item.data:
                self._sends.popleft()
            else:
                delay = 40 if written else 150  # The firmware empties its buffer at its own pace.
        self._sync_pending()
        if not self._flush_deferred() and self._sends:
            self._send_timer.start(delay)

    def _rtt_send_failed(self, message: str) -> None:
        item, self._lane, self._lane_item = self._lane_item, False, None
        running = self.rtt.snapshot.get("state") == "running"
        if item is not None and self._sends and self._sends[0] is item and running:
            # Refused while capture runs: trying the same bytes again would fail the same way.
            self._sends.popleft()
            self.rtt.note(f"发送失败，放弃 {human_size(len(item.data))}：{message}", "error")
            self.rtt.show_banner("error", "RTT 发送失败", message)
        # Otherwise capture paused or lost the target meanwhile; the bytes wait for it to run again.
        self._sync_pending()
        if not self._flush_deferred() and self._sends:
            self._send_timer.start(150)

    def _flush_deferred(self) -> bool:
        """Run the flow command that waited for an RTT send; True when there was one."""
        if self._deferred is None:
            return False
        (command, params), self._deferred = self._deferred, None
        if self._flow is None:
            return False
        if self._flow.cancelled:
            self._finish("warning", "已取消", "没有执行任何操作。")
        else:
            self._submit(command, params)
        return True

    def _drop_sends(self, reason: str) -> None:
        dropped = sum(len(item.data) for item in self._sends)
        self._sends.clear()
        self._send_timer.stop()
        self._sync_pending()
        if dropped:
            self.rtt.note(f"{reason}，放弃 {human_size(dropped)} 尚未写入的数据", "warning")

    def _rtt_cancel_sends(self) -> None:
        self._drop_sends("已取消发送")

    # --- variable watch -----------------------------------------------------------------------

    def _watch_start(self) -> None:
        page = self.variables
        if not page.start_button.isEnabled():
            return
        try:
            params = page.start_params()
        except ToolError as exc:
            page.show_banner("error", "无法开始采样", str(exc))
            return
        flow = self._start_flow("watch_start", "watch")
        if flow:
            flow.attach = True  # Watching must not reset or halt firmware that is already running.
            self._with_connection(lambda: self._submit("watch_start", params))
        else:
            page.start_failed()

    def _watch_command(self, command: str) -> None:
        if self._start_flow(command, "watch"):
            self._submit(command)

    def _on_watch_command(self, command: str, data: dict) -> None:
        self.variables.apply_status(data)
        if command == "watch_start":
            reads = data.get("reads") or []
            self._append_log(
                "INFO",
                f"开始变量采样：{data.get('ranges', 0)} 项，{data.get('bytes', 0)} 字节，"
                f"周期 {data.get('interval_ms', '')} ms，每次 {len(reads)} 段读取",
            )
        elif command == "watch_stop":
            self._append_log("INFO", f"变量采样已停止：共 {int(data.get('samples', 0)):,} 个采样")
        self._update_watch_pill()
        self._finish(done=WATCH_DONE[command])

    def _watch_event(self, event: dict) -> None:
        if event.get("event") == "watch_state":
            if event.get("state") == "waiting" and event.get("connected") is False and self.connected:
                # The worker dropped the session on a transport error; keep the connection bar truthful.
                self._connection_changed(False)
                self._append_log("WARNING", f"变量采样发现探针连接中断：{event.get('error', '')}")
                self._refresh_status()
            elif event.get("state") == "error":
                self._append_log("ERROR", f"变量采样读取失败：{event.get('error', '')}")
        self.variables.handle_event(event)
        if event.get("event") == "watch_state":
            self._update_watch_pill()
            self._update_enabled()

    def _update_watch_pill(self) -> None:
        page = self.variables
        text, level = WATCH_PILLS.get(page.snapshot.get("state", ""), ("", "neutral"))
        if page.active and text:
            self.watch_pill.set_state(text, level)
            self.watch_pill.show()
        else:
            self.watch_pill.hide()

    # --- diagnostics --------------------------------------------------------------------------

    def _take_snapshot(self) -> None:
        page = self.diagnostics
        if not page.snapshot_button.isEnabled():
            return
        params = page.snapshot_params()
        flow = self._start_flow("core_snapshot", "diagnostics")
        if flow:
            flow.attach = True  # A fault on the target must survive the connection: no reset, no halt.
            self._with_connection(lambda: self._submit("core_snapshot", params))

    def _on_core_snapshot(self, snapshot: dict) -> None:
        after = snapshot.get("state_after") or ""
        if after:
            self._set_state(after)
        core = (snapshot.get("core") or {}).get("name") or "内核"
        before = state_label(snapshot.get("state_before") or "")[0]
        how = "暂停后读取" if snapshot.get("halted") else "未暂停"
        self._append_log(
            "INFO",
            f"已读取快照：{core}，读取前{before}，{how}，读取后{state_label(after)[0] if after else '未知'}",
        )
        page = self.diagnostics
        page.show_part("fault")
        page.show_snapshot(snapshot)
        warning = snapshot.get("warning")
        if warning:
            self._append_log("WARNING", warning)
            self._finish("warning", "恢复运行失败", f"{warning}。可以在设备页恢复运行。", done="快照已读取")
        else:
            self._finish(done="快照已读取")

    def _read_registers(self, registers: list) -> None:
        """Read peripheral registers for the diagnostics page, in commands of at most MAX_MMIO."""
        if not registers:
            return
        flow = self._start_flow("read_mmio", "diagnostics")
        if not flow:
            return
        flow.attach = True  # Reading registers must not reset or halt the firmware.
        chunks = [registers[start : start + MAX_MMIO] for start in range(0, len(registers), MAX_MMIO)]
        flow.data.update(chunks=chunks[1:], read=0, failed=0)
        self._with_connection(lambda: self._submit("read_mmio", {"registers": chunks[0]}))

    def _on_read_mmio(self, data: dict) -> None:
        self.diagnostics.show_values(data)
        if data.get("state"):
            self._set_state(data["state"])
        flow = self._flow
        if flow is None:
            return
        values = data.get("values") or []
        flow.data["read"] = flow.data.get("read", 0) + sum(1 for entry in values if "value" in entry)
        flow.data["failed"] = flow.data.get("failed", 0) + sum(1 for entry in values if "value" not in entry)
        if flow.data.get("chunks") and not flow.cancelled:
            self._submit("read_mmio", {"registers": flow.data["chunks"].pop(0)})
            return
        read, failed = flow.data["read"], flow.data["failed"]
        name = self.diagnostics.peripheral() or "外设"
        if flow.cancelled:
            self._append_log("WARNING", f"读取 {name} 已取消：已读取 {read} 个寄存器")
            self._finish("warning", "已取消", f"已读取 {read} 个寄存器，其余没有读取。")
        elif failed:
            self._append_log("WARNING", f"已读取 {name}：{read} 个寄存器，{failed} 个读取失败")
            self._finish(
                "warning",
                f"{failed} 个寄存器读取失败",
                "失败的寄存器在“值”一列标出原因，鼠标悬停可以看到说明。",
                done=f"已读取 {read} 个寄存器",
            )
        else:
            self._append_log("INFO", f"已读取 {name}：{read} 个寄存器")
            self._finish(done=f"已读取 {read} 个寄存器")

    # --- device data --------------------------------------------------------------------------

    def _set_device(self, info: dict) -> None:
        self._device = dict(info)
        regions = list(info.get("regions", []))
        target = self.connection.target.currentText().strip()
        if target and regions:
            self._known_regions[target] = regions
        self._apply_regions(regions)
        self.device.show_info(info)
        self.rtt.set_target(True, info.get("state", ""))
        self.variables.set_device(info)
        self.diagnostics.set_device(info)

    def _set_state(self, state: str) -> None:
        if self.connected and self._device:
            self._device["state"] = state
            self.device.set_state(state)
            self.rtt.set_target(True, state)
            self._refresh_status()

    def _apply_regions(self, regions: list) -> None:
        for page in (self.program, self.memory, self.erase, self.backup, self.variables):
            page.set_regions(regions)

    def _apply_known_regions(self) -> None:
        # The memory map of a target seen before lets previews show regions before connecting.
        if not self.connected:
            regions = self._known_regions.get(self.connection.target.currentText().strip(), [])
            self._apply_regions(regions if isinstance(regions, list) else [])

    # --- firmware file ------------------------------------------------------------------------

    def _choose_firmware(self, path: str) -> None:
        if self._flow is not None:
            return
        path = os.path.normpath(path)
        if path != self.program.path():
            self.program.clear_banner()  # The last result belongs to the previous file.
        self._set_firmware(path)
        self._add_recent(path)
        self._append_log("INFO", f"已选择固件：{path}")

    def _choose_images(self, paths: list) -> None:
        """Several files chosen at once: they replace the selection and are programmed together."""
        if self._flow is not None:
            return
        entries = self._new_entries([], paths)
        if len(entries) == 1:
            self._choose_firmware(entries[0]["path"])
            return
        self.program.clear_banner()
        self._set_images(entries)
        for entry in reversed(entries):
            self._add_recent(entry["path"])
        self._append_log(
            "INFO", f"已选择 {len(entries)} 个镜像：" + "、".join(Path(e["path"]).name for e in entries)
        )

    def _add_images(self, paths: list) -> None:
        if self._flow is not None:
            return
        current = self.program.image_entries() if self.program.path() else []
        entries = self._new_entries(current, paths)
        added = entries[len(current) :]
        if not added:
            return
        self.program.clear_banner()
        self._set_images(entries)
        for entry in added:
            self._add_recent(entry["path"])
        self._append_log("INFO", "已添加镜像：" + "、".join(Path(e["path"]).name for e in added))

    def _new_entries(self, current: list[dict], paths: list) -> list[dict]:
        """``current`` plus the files not in it yet, at most MAX_IMAGES; a BIN starts without an address."""
        entries = list(current)
        known = {os.path.normcase(os.path.abspath(entry["path"])) for entry in entries}
        for path in paths:
            path = os.path.normpath(path)
            key = os.path.normcase(os.path.abspath(path))
            if key in known:
                continue
            if len(entries) >= MAX_IMAGES:
                self.program.show_banner("warning", f"最多 {MAX_IMAGES} 个镜像", "多出的文件没有添加。")
                break
            known.add(key)
            entries.append({"path": path, "base": ""})
        return entries

    def _remove_image(self, index: int) -> None:
        if self._flow is not None:
            return
        entries = self.program.image_entries()
        if 0 <= index < len(entries):
            removed = entries.pop(index)
            self.program.clear_banner()
            self._set_images(entries)
            self._append_log("INFO", f"已移除镜像：{Path(removed['path']).name}")

    def _set_firmware(self, path: str) -> None:
        self._set_images([{"path": path, "base": self.program.base.text()}] if path else [])

    def _set_images(self, entries: list[dict]) -> None:
        self._inspect_timer.stop()
        self.program.set_images(entries)
        # The taskbar then tells which firmware each window holds.
        name = Path(entries[0]["path"]).name if entries else ""
        if len(entries) > 1:
            name += f" 等 {len(entries)} 个镜像"
        self.setWindowTitle(f"{name} — {self._title}" if name else self._title)
        self.rtt.set_program_file(entries[0]["path"] if entries else "")
        self.variables.set_program_file(entries[0]["path"] if entries else "")
        self.diagnostics.set_program_file(entries[0]["path"] if entries else "")
        self._image = None
        self._inspect_token = -1
        self._file_signature = None
        self._file_updated = None
        self._watch([entry["path"] for entry in entries])
        if entries:
            self._inspect()
        self._update_enabled()

    def _watch(self, paths: list[str]) -> None:
        watched = self.watcher.files() + self.watcher.directories()
        if watched:
            self.watcher.removePaths(watched)
        existing = [path for path in paths if os.path.exists(path)]
        if existing:
            # Build tools often replace the file, which drops a file watch; the folder watch stays.
            folders = list(dict.fromkeys(os.path.dirname(path) or "." for path in existing))
            self.watcher.addPaths(existing + folders)

    @staticmethod
    def _signature(path: str):
        try:
            stat = os.stat(path)
        except OSError:
            return None
        return stat.st_mtime_ns, stat.st_size

    def _signatures(self) -> tuple:
        return tuple(self._signature(path) for path in self.program.paths())

    def _base_changed(self) -> None:
        if self.program.path() and (self.program.is_bin() or self.program.multiple()):
            if self._flow is None:
                self.program.clear_banner()
            self._image = None
            self._update_enabled()
            self._inspect_timer.start()

    def _inspect(self, reason: str = "") -> None:
        path = self.program.path()
        if not path:
            return
        try:
            specs = self.program.image_specs()
        except ToolError as exc:
            self._image = None
            self._inspect_token = -1
            self.program.show_image_error(str(exc))
            self._update_enabled()
            return
        self._file_signature = self._signatures()
        self._inspect_reason = reason
        if len(specs) > 1:
            self._inspect_token = self.inspector.inspect_images(specs)
        else:
            self._inspect_token = self.inspector.inspect(path, specs[0]["base_address"])
        self.program.show_inspecting()

    def _check_file(self) -> None:
        paths = self.program.paths()
        if not paths:
            return
        for path in paths:
            if path not in self.watcher.files() and os.path.exists(path):
                self.watcher.addPath(path)
        signature = self._signatures()
        if signature == self._file_signature:
            return
        missing = next((path for path, stat in zip(paths, signature) if stat is None), None)
        if missing is not None:
            self._file_signature = None
            self._image = None
            self._inspect_token = -1
            self.program.show_image_error(f"找不到文件：{missing}\n可能已被删除、移动，或正在重新生成。")
            self._update_enabled()
            return
        self._file_updated = datetime.now()
        self._inspect("changed")

    def _inspected(self, token: int, summary: dict) -> None:
        if token != self._inspect_token:
            return
        self._image = summary
        self.program.show_image(summary)
        if self._inspect_reason == "changed":
            sha = summary.get("sha256")
            self._append_log(
                "INFO", f"固件已更新：{summary['name']}" + (f" · SHA256 {sha[:16]}…" if sha else "")
            )
        self._update_file_state()
        self._update_enabled()

    def _inspect_failed(self, token: int, message: str) -> None:
        if token != self._inspect_token:
            return
        self._image = None
        self.program.show_image_error(message)
        self._update_enabled()

    def _update_file_state(self) -> None:
        image, last = self._image, self._last_flash
        if image and last and last.get("sha256") == fingerprint(image):
            try:
                stamp = when(datetime.fromisoformat(str(last.get("time", ""))))
            except ValueError:
                stamp = ""
            self.program.set_file_state(f"已于 {stamp} 烧录" if stamp else "已烧录", "success")
        elif image and self._file_updated:
            self.program.set_file_state(f"文件已更新 · {self._file_updated:%H:%M:%S}", "accent")
        else:
            self.program.set_file_state("", "neutral")

    def _add_recent(self, path: str) -> None:
        key = os.path.normcase(os.path.abspath(path))
        others = [item for item in self._recent if os.path.normcase(os.path.abspath(item)) != key]
        self._recent = [path, *others][:MAX_RECENT]
        self.program.set_recent(self._recent)

    def _clear_recent(self) -> None:
        self._recent = [self.program.path()] if self.program.path() else []
        self.program.set_recent(self._recent)

    # --- files: memory export, profiles -------------------------------------------------------

    def _export_memory(self) -> None:
        model = self.memory.model
        if not model.raw:
            return
        name = f"memory_{model.address:08X}_{len(model.raw):X}.bin"
        path, _ = QFileDialog.getSaveFileName(self, "导出读取结果", name, "BIN 文件 (*.bin)")
        if not path:
            return
        try:
            Path(path).write_bytes(model.raw)
        except OSError as exc:
            self.memory.show_banner("error", "导出失败", str(exc))
            return
        self._append_log("INFO", f"已导出 {len(model.raw):,} 字节：{path}")
        self.memory.show_banner("success", "已导出", f"{len(model.raw):,} 字节 → {path}")

    def _profile_data(self) -> dict:
        entries = self.program.image_entries() if self.program.path() else []
        first = entries[0]["base"] if len(entries) > 1 and entries[0]["base"] else self.program.base.text()
        return {
            "connection": self.connection.raw_config(),
            "program": {
                "path": self.program.path(),
                "base_address": first,
                "extra_images": [{"path": e["path"], "base_address": e["base"]} for e in entries[1:]],
                "preserve": self.program.preserve.isChecked(),
                "run_after": self.program.run_after.isChecked(),
                "reset_before": self.program.reset_before.isChecked(),
            },
            "memory": {
                "address": self.memory.address.text(),
                "length": self.memory.length.text(),
                "write_address": self.memory.write_address.text(),
            },
            "erase": {"address": self.erase.address.text(), "length": self.erase.length.text()},
            "backup": self.backup.config_data(),
            "rtt": self.rtt.config_data(),
            "serial": self.serial.config_data(),
            "debug": self.device.debug.config_data(),
            "flows": self.program.flows.config_data(),
            "watch": self.variables.config_data(),
            "diagnostics": self.diagnostics.config_data(),
        }

    def _apply_profile(self, data: dict) -> None:
        connection = data.get("connection") or {}
        program = data.get("program") or {}
        memory = data.get("memory") or {}
        erase = data.get("erase") or {}
        self.connection.apply_config(connection)
        self.rtt.apply_config(data.get("rtt"))  # Absent in profiles saved before the RTT page.
        self.serial.apply_config(data.get("serial"))  # Absent before the serial terminal.
        self.device.debug.apply_config(data.get("debug"))  # Absent before the debug service.
        # Absent before automatic verification; relative paths in flows are read from the project's folder.
        self.program.flows.apply_config(data.get("flows"), self._profile_base)
        self.variables.apply_config(data.get("watch"))  # Absent before the variable page.
        self.diagnostics.apply_config(data.get("diagnostics"))  # Absent before the diagnostics page.
        self.program.base.setText(str(program.get("base_address", "0x00000000")))
        self.program.preserve.setChecked(bool(program.get("preserve", True)))
        self.program.run_after.setChecked(bool(program.get("run_after", True)))
        self.program.reset_before.setChecked(bool(program.get("reset_before", True)))
        self.memory.address.setText(str(memory.get("address", "0x00000000")))
        self.memory.length.setText(str(memory.get("length", "0x100")))
        self.memory.write_address.setText(str(memory.get("write_address", "0x00000000")))
        self.erase.address.setText(str(erase.get("address", "0x00000000")))
        self.erase.length.setText(str(erase.get("length", "0x1000")))
        self.backup.apply_config(data.get("backup"))  # Absent in profiles saved before backups.
        path = str(program.get("path") or "")
        extra = program.get("extra_images")
        entries = [{"path": path, "base": self.program.base.text()}] if path else []
        if path and isinstance(extra, list):
            entries += [
                {"path": str(item["path"]), "base": str(item.get("base_address") or "")}
                for item in extra[: MAX_IMAGES - 1]
                if isinstance(item, dict) and item.get("path")
            ]
        if [entry["path"] for entry in entries] != (self.program.paths() if self.program.path() else []):
            self._set_images(entries)
        self._apply_known_regions()

    def _read_settings(self) -> tuple[dict, str]:
        if not Path(self._settings_path).exists():
            return {}, ""
        try:
            return load_profile(self._settings_path), ""
        except (OSError, ValueError, ToolError) as exc:
            return {}, f"读取界面设置失败，已使用默认值：{exc}"

    def _restore(self, settings: dict, ui: dict) -> None:
        root = tool_root()  # Files inside the tool folder were saved relative to it.
        ui = local_paths(ui, lambda path: absolute_path(path, root))
        recent = ui.get("recent")
        self._recent = (
            [item for item in recent if isinstance(item, str)][:MAX_RECENT]
            if isinstance(recent, list)
            else []
        )
        self.program.set_recent(self._recent)
        last = ui.get("last_flash")
        self._last_flash = last if isinstance(last, dict) else None
        regions = ui.get("regions")
        self._known_regions = regions if isinstance(regions, dict) else {}
        self.backup.set_folder(folder_from(ui.get("backup_folder"), default_backup_dir()))
        self.compare.apply_config(ui.get("compare"))
        try:
            self._apply_profile(profile_paths(settings, lambda path: absolute_path(path, root)))
        except (AttributeError, TypeError, ValueError) as exc:
            self._append_log("WARNING", f"部分界面设置无效，已忽略：{exc}")
        self.connection.apply_local_openocd(ui.get("openocd"))  # Program and commands: this computer only.
        self.program.flows.apply_view(ui.get("flows"))
        self.program.set_mode(ui.get("program_mode"))
        geometry = ui.get("geometry")
        if isinstance(geometry, str):
            self.restoreGeometry(QByteArray.fromBase64(geometry.encode("ascii")))
        height = ui.get("console_height")
        if isinstance(height, int) and height > 0:
            self._console_height = height
        if ui.get("console"):
            QTimer.singleShot(0, lambda: self._set_console(True))
        page = ui.get("page")
        if isinstance(page, int) and not isinstance(page, bool) and 0 <= page < len(OLD_PAGES):
            page = OLD_PAGES[page]  # Saved by an earlier version, before the storage pages.
        self._navigate(PAGES.index(page) if page in PAGES else 0)
        if ui.get("memory_mode") in (0, 1):
            self.memory.mode.setCurrentIndex(ui["memory_mode"])
        self.rtt.apply_view(ui.get("rtt"))
        self.serial.apply_view(ui.get("serial"))
        self._set_terminal_mode("serial" if ui.get("terminal") == "serial" else "rtt")
        self.variables.apply_view(ui.get("watch"))
        self.diagnostics.apply_view(ui.get("diagnostics"))
        window = ui.get("rtt_window")
        if isinstance(window, dict):
            if isinstance(window.get("geometry"), str):
                self._rtt_geometry = QByteArray.fromBase64(window["geometry"].encode("ascii"))
            if window.get("detached") is True:  # After this window shows, so the terminal opens on top.
                QTimer.singleShot(0, lambda: self._closing or self._detach_rtt(activate=False))
        window = ui.get("serial_window")
        if isinstance(window, dict):
            if isinstance(window.get("geometry"), str):
                self._serial_geometry = QByteArray.fromBase64(window["geometry"].encode("ascii"))
            if window.get("detached") is True:
                QTimer.singleShot(0, lambda: self._closing or self._detach_serial(activate=False))

    def _settings_data(self) -> dict:
        if not self.console_panel.isHidden():
            self._console_height = self.console_panel.height()
        data = self._profile_data()
        data["ui"] = {
            "theme": self._theme_mode,
            "page": self._current_page(),
            "memory_mode": self.memory.mode.currentIndex(),
            "recent": self._recent,
            "console": not self.console_panel.isHidden(),
            "console_height": self._console_height,
            "geometry": self.saveGeometry().toBase64().data().decode("ascii"),
            "last_flash": self._last_flash,
            "regions": self._known_regions,
            "rtt": self.rtt.view_data(),
            "rtt_window": self._rtt_window_data(),
            "serial": self.serial.view_data(),
            "serial_window": self._serial_window_data(),
            "terminal": self.terminal_mode,
            "openocd": self.connection.local_openocd(),
            "program_mode": self.program.mode,
            "flows": self.program.flows.view_data(),
            "backup_folder": saved_dir(self.backup.folder(), default_backup_dir()),
            "compare": self.compare.config_data(),
            "watch": self.variables.view_data(),
            "diagnostics": self.diagnostics.view_data(),
        }
        return data

    def _rtt_window_data(self) -> dict:
        geometry = self.rtt_window.saveGeometry() if self.rtt_detached else self._rtt_geometry
        data: dict = {"detached": self.rtt_detached}
        if not geometry.isEmpty():
            data["geometry"] = geometry.toBase64().data().decode("ascii")
        return data

    def _serial_window_data(self) -> dict:
        geometry = self.serial_window.saveGeometry() if self.serial_detached else self._serial_geometry
        data: dict = {"detached": self.serial_detached}
        if not geometry.isEmpty():
            data["geometry"] = geometry.toBase64().data().decode("ascii")
        return data

    def _save_settings(self) -> None:
        # Files inside the tool folder are kept relative to it, so they follow when the tool moves.
        root = tool_root()

        def written(path: str) -> str:
            return relative_path(path, root)

        data = profile_paths(self._settings_data(), written)
        data["ui"] = local_paths(data["ui"], written)
        try:
            save_profile(self._settings_path, data)
        except OSError as exc:
            self._append_log("WARNING", f"保存界面设置失败：{exc}")

    def save_project(self, path: str) -> None:
        """Write the project file. The files it names are kept relative to its folder (paths.relative_path,
        "../" too), so the project folder can move to another place or computer (raises OSError)."""
        folder = os.path.dirname(os.path.abspath(path))
        save_profile(
            path, profile_paths(self._profile_data(), lambda item: relative_path(item, folder, outside=True))
        )

    def _load_profile(self, path: str) -> bool:
        try:
            self._profile_base = os.path.dirname(os.path.abspath(path))
            folder = self._profile_base
            self._apply_profile(profile_paths(load_profile(path), lambda item: absolute_path(item, folder)))
        except (OSError, ValueError, TypeError, AttributeError, ToolError) as exc:
            self._append_log("ERROR", f"加载项目配置失败：{exc}")
            self._page(self._current_page()).show_banner("error", "无法加载项目配置", str(exc))
            return False
        self._append_log("INFO", f"已加载项目配置：{path}（不会自动连接或执行操作）")
        return True

    def _load_profile_dialog(self) -> None:
        path, _ = QFileDialog.getOpenFileName(self, "打开项目配置", "", "项目配置 (*.json)")
        if path:
            self._load_profile(path)

    def _save_profile_dialog(self) -> None:
        path, _ = QFileDialog.getSaveFileName(
            self, "保存项目配置", "daplink-project.json", "项目配置 (*.json)"
        )
        if not path:
            return
        try:
            self.save_project(path)
        except OSError as exc:
            self._page(self._current_page()).show_banner("error", "保存项目配置失败", str(exc))
            return
        self._append_log("INFO", f"已保存项目配置：{path}")

    def _about(self) -> None:
        backend = "模拟（不访问硬件）" if self.demo else "pyOCD，在独立的后端进程中运行"
        QMessageBox.about(
            self,
            "关于 DAPLink Tools",
            f"<b>DAPLink Tools {__version__}</b><p>CMSIS-DAP 固件烧录与内存工具。</p>"
            f"<p>后端：{backend}<br>界面设置：{html.escape(self._settings_path)}</p>",
        )

    # --- window events ------------------------------------------------------------------------

    def _dropped_paths(self, event) -> list[str]:
        """Firmware files dropped on the window; the storage pages take files on their own fields."""
        urls = event.mimeData().urls()
        if self._flow is not None or self._confirming or not 1 <= len(urls) <= MAX_IMAGES:
            return []
        if self._current_page() in {"backup", "compare"}:
            return []
        paths = [native_path(url.toLocalFile()) for url in urls if url.isLocalFile()]
        if len(paths) != len(urls) or not all(path.lower().endswith(FIRMWARE_SUFFIXES) for path in paths):
            return []
        return paths

    def _dropped_path(self, event) -> str | None:
        paths = self._dropped_paths(event)
        return paths[0] if len(paths) == 1 else None

    def _drops_on_memory(self, path: str) -> bool:
        return (
            self.pages.currentIndex() == 1
            and self.memory.mode.currentIndex() == 1
            and path.lower().endswith(".bin")
        )

    def _drops_on_rtt(self, path: str) -> bool:
        """An ELF dropped on the RTT page gives the control block symbol, unless capture is running."""
        return (
            self._current_page() == "rtt"
            and path.lower().endswith(ELF_SUFFIXES)
            and not self.rtt.snapshot.get("enabled")
        )

    def _drops_on_variables(self, path: str) -> bool:
        """An ELF dropped on the variable page names its variables."""
        return self._current_page() == "watch" and path.lower().endswith(ELF_SUFFIXES)

    def dragEnterEvent(self, event) -> None:  # noqa: N802
        paths = self._dropped_paths(event)
        if paths:
            event.acceptProposedAction()
            single = paths[0] if len(paths) == 1 else ""
            if not single or not (
                self._drops_on_memory(single)
                or self._drops_on_rtt(single)
                or self._drops_on_variables(single)
            ):
                self.program.set_drag_active(True)

    def dragLeaveEvent(self, event) -> None:  # noqa: N802
        self.program.set_drag_active(False)

    def dropEvent(self, event) -> None:  # noqa: N802
        self.program.set_drag_active(False)
        paths = self._dropped_paths(event)
        if len(paths) > 1:
            self._navigate(0)
            self._choose_images(paths)
            event.acceptProposedAction()
            return
        path = paths[0] if paths else None
        if not path:
            return
        if self._drops_on_memory(path):
            self.memory.set_write_file(path)
        elif self._drops_on_rtt(path):
            self.rtt.set_elf(path)
            if self.rtt_detached:  # Dropped on the placeholder: show where it went.
                self._raise_rtt_window()
        elif self._drops_on_variables(path):
            self.variables.set_elf(path)
        else:
            self._navigate(0)
            self._choose_firmware(path)
        event.acceptProposedAction()

    def closeEvent(self, event) -> None:  # noqa: N802
        if not self._closing and not self.confirm_gdb_clients("关闭窗口"):
            event.ignore()
            return
        if (self.client.busy and not self._lane) or self._flow is not None or self._confirming:
            QMessageBox.information(
                self, "任务进行中", "任务还在执行。请等它完成，或先取消并等它安全停止，再关闭窗口。"
            )
            event.ignore()
            return
        # Unsent RTT bytes are dropped; a write already in flight finishes first (milliseconds).
        self._closing = True
        self._sends.clear()
        self._send_timer.stop()
        deadline = QElapsedTimer()
        deadline.start()
        while self._lane and self.client.busy and deadline.elapsed() < 2000:
            self.client.process.waitForReadyRead(100)
        self._save_settings()
        self.variables.shutdown()  # Its record ends here; the worker stops the watch on shutdown.
        if not self.client.shutdown():
            self._closing = False
            self._sync_pending()
            QMessageBox.information(self, "正在释放探针", "后端仍在释放探针，请稍后再关闭。")
            event.ignore()
            return
        self.inspector.wait(2000)
        self.storage.wait(5000)
        self.comparer.wait(5000)
        self.variables.wait(5000)
        self.diagnostics.wait(5000)
        if self.rtt_window is not None:  # The terminal's window closes with the application.
            self._dock_rtt(False)
            self.rtt_window.close()
            self.rtt_window.deleteLater()
            self.rtt_window = None
        if self.serial_window is not None:
            self._dock_serial(False)
            self.serial_window.close()
            self.serial_window.deleteLater()
            self.serial_window = None
        event.accept()
