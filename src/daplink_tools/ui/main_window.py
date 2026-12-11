from __future__ import annotations

import base64
from datetime import datetime
from pathlib import Path

from PySide6.QtCore import QSize, QStandardPaths, Qt, QTimer
from PySide6.QtGui import QFontDatabase
from PySide6.QtWidgets import (
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLayout,
    QListWidget,
    QListWidgetItem,
    QMainWindow,
    QMessageBox,
    QPlainTextEdit,
    QProgressBar,
    QScrollArea,
    QStackedWidget,
    QVBoxLayout,
    QWidget,
)

from daplink_tools import __version__
from daplink_tools.core.models import ToolError, number
from daplink_tools.settings import load_profile, save_profile

from .client import WorkerClient
from .icons import icon
from .pages import (
    FIRMWARE_SUFFIXES,
    ConnectionPanel,
    DevicePage,
    ErasePage,
    MemoryPage,
    ProgramPage,
    button,
    description,
)


class MainWindow(QMainWindow):
    def __init__(self, demo: bool = False, profile: str | None = None):
        super().__init__()
        self.setWindowTitle(f"DAPLink Tools {__version__}" + (" · 模拟模式" if demo else ""))
        self.resize(1240, 860)
        self.setMinimumSize(1040, 740)
        self.setAcceptDrops(True)
        self.connected = False
        self._confirming = False
        self._device_info: dict = {}
        self._startup_profile = profile
        self._restored_settings = False
        self._settings_path = str(
            Path(QStandardPaths.writableLocation(QStandardPaths.StandardLocation.AppConfigLocation))
            / "settings.local.json"
        )
        self.client = WorkerClient(demo, self)
        self._build_ui(demo)
        self._wire()
        self._update_enabled()
        self._append_log(
            "INFO",
            "模拟模式：全部数据仅存于内存，不访问硬件。"
            if demo
            else "后端初始化中。连接前请选择正确目标；自动解锁擦除已禁用。",
        )
        QTimer.singleShot(0, self.client.start)

    def _build_ui(self, demo: bool):
        central = QWidget()
        central.setObjectName("appSurface")
        self.setCentralWidget(central)
        shell = QHBoxLayout(central)
        shell.setContentsMargins(0, 0, 0, 0)
        shell.setSpacing(0)
        navigation_column = QFrame()
        navigation_column.setObjectName("sidebar")
        navigation_column.setFixedWidth(190)
        nav_layout = QVBoxLayout(navigation_column)
        nav_layout.setContentsMargins(16, 28, 16, 20)
        nav_layout.setSpacing(22)
        brand = QHBoxLayout()
        brand.setSpacing(10)
        logo = QLabel()
        logo.setObjectName("brandLogo")
        logo.setPixmap(icon("chip", "#ffffff").pixmap(25, 25))
        logo.setAlignment(Qt.AlignmentFlag.AlignCenter)
        logo.setFixedSize(40, 40)
        brand.addWidget(logo)
        brand_text = QVBoxLayout()
        brand_text.setSpacing(4)
        brand_title = QLabel("DAPLink")
        brand_title.setObjectName("brandTitle")
        brand_caption = QLabel("DEVICE TOOLBOX")
        brand_caption.setObjectName("brandCaption")
        brand_text.addWidget(brand_title)
        brand_text.addWidget(brand_caption)
        brand.addLayout(brand_text)
        nav_layout.addLayout(brand)
        nav_label = QLabel("工作空间")
        nav_label.setObjectName("navCaption")
        nav_layout.addWidget(nav_label)
        self.navigation = QListWidget()
        self.navigation.setObjectName("navigation")
        self.navigation.setIconSize(QSize(20, 20))
        self.navigation.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.navigation.setSpacing(5)
        for name, glyph in [
            ("固件烧录", "download"),
            ("内存读写", "memory"),
            ("擦除工具", "erase"),
            ("设备与控制", "device"),
        ]:
            item = QListWidgetItem(icon(glyph, "#a6b3ce"), name)
            item.setSizeHint(QSize(130, 46))
            self.navigation.addItem(item)
        self.navigation.setCurrentRow(0)
        nav_layout.addWidget(self.navigation, 1)
        self.backend_status = QLabel("○  后端启动中")
        self.backend_status.setObjectName("backendStatus")
        nav_layout.addWidget(self.backend_status)
        self.restart = button("重启后端", self.client.start)
        self.restart.setObjectName("sidebarButton")
        self.restart.setIcon(icon("refresh", "#a6b3ce"))
        nav_layout.addWidget(self.restart)
        version = QLabel(f"v{__version__}  ·  CMSIS-DAP")
        version.setObjectName("sidebarVersion")
        nav_layout.addWidget(version)
        shell.addWidget(navigation_column)

        content = QWidget()
        content.setObjectName("workspace")
        root = QVBoxLayout(content)
        root.setContentsMargins(28, 24, 28, 18)
        root.setSpacing(18)
        header = QHBoxLayout()
        title_column = QVBoxLayout()
        title_column.setSpacing(6)
        self.page_title = QLabel("固件烧录")
        self.page_title.setObjectName("pageTitle")
        self.page_description = description("选择固件，一键完成烧录与校验。")
        self.page_description.setWordWrap(False)
        title_column.addWidget(self.page_title)
        title_column.addWidget(self.page_description)
        header.addLayout(title_column, 1)
        self.badge = QLabel("模拟模式" if demo else "pyOCD")
        self.badge.setObjectName("modeBadge")
        self.badge.setFixedHeight(28)
        self.badge.setAlignment(Qt.AlignmentFlag.AlignCenter)
        if demo:
            self.badge.setProperty("demo", True)
        header.addWidget(self.badge)
        self.badge.setToolTip("全部操作仅作用于模拟内存，不访问硬件" if demo else "CMSIS-DAP / pyOCD 后端")
        self.load_button = button("打开项目", self._load_profile_dialog)
        self.load_button.setIcon(icon("folder"))
        self.save_button = button("保存", self._save_profile_dialog)
        self.save_button.setIcon(icon("save"))
        self.load_button.setProperty("quiet", True)
        self.save_button.setProperty("quiet", True)
        header.addWidget(self.load_button)
        header.addWidget(self.save_button)
        root.addLayout(header)
        self.connection = ConnectionPanel()
        root.addWidget(self.connection)

        self.pages = QStackedWidget()
        self.program = ProgramPage()
        self.memory = MemoryPage()
        self.erase = ErasePage()
        self.device = DevicePage()
        # Keep the primary programming action outside the scrollable page, so it
        # stays reachable with a small window or expanded diagnostics.
        self.program.layout().removeWidget(self.program.action_bar)
        for page in [self.program, self.memory, self.erase, self.device]:
            scroll = QScrollArea()
            scroll.setWidgetResizable(True)
            scroll.setFrameShape(QScrollArea.Shape.NoFrame)
            scroll.setObjectName("pageScroll")
            page.layout().setSizeConstraint(QLayout.SizeConstraint.SetMinimumSize)
            scroll.setWidget(page)
            self.pages.addWidget(scroll)
        root.addWidget(self.pages, 1)
        root.addWidget(self.program.action_bar)
        self.log_panel = QFrame()
        self.log_panel.setObjectName("logPanel")
        log_layout = QVBoxLayout(self.log_panel)
        log_layout.setContentsMargins(14, 8, 14, 8)
        log_layout.setSpacing(8)
        log_header = QHBoxLayout()
        self.log_toggle = button("操作日志", self._toggle_log)
        self.log_toggle.setCheckable(True)
        self.log_toggle.setProperty("quiet", True)
        self.log_toggle.setIcon(icon("chevron"))
        log_header.addWidget(self.log_toggle)
        self.log_summary = description("等待操作")
        log_header.addWidget(self.log_summary, 1)
        log_header.addStretch()
        for control in [button("导出", self._save_log), button("清空", lambda: self.log_view.clear())]:
            control.setProperty("quiet", True)
            log_header.addWidget(control)
        log_layout.addLayout(log_header)
        self.log_view = QPlainTextEdit()
        self.log_view.setObjectName("operationLog")
        self.log_view.setReadOnly(True)
        self.log_view.setMaximumBlockCount(5000)
        self.log_view.setFont(QFontDatabase.systemFont(QFontDatabase.SystemFont.FixedFont))
        self.log_view.setFixedHeight(155)
        self.log_view.hide()
        log_layout.addWidget(self.log_view)
        root.addWidget(self.log_panel)

        progress_row = QHBoxLayout()
        self.phase = QLabel("正在启动后端…")
        self.phase.setObjectName("taskPhase")
        self.progress = QProgressBar()
        self.progress.setRange(0, 100)
        self.progress.setValue(0)
        self.progress.setFixedHeight(5)
        self.progress.setMaximumWidth(240)
        self.progress.setTextVisible(False)
        self.cancel = button("取消任务", self.client.cancel)
        progress_row.addWidget(description("任务状态"))
        progress_row.addWidget(self.phase)
        progress_row.addStretch()
        progress_row.addWidget(self.progress, 1)
        progress_row.addWidget(self.cancel)
        root.addLayout(progress_row)
        shell.addWidget(content, 1)
        self.status = QLabel("未连接")
        self.statusBar().addWidget(self.status, 1)
        self.statusBar().addPermanentWidget(QLabel("自动解锁已关闭"))

    def _toggle_log(self):
        expanded = self.log_toggle.isChecked()
        self.log_view.setVisible(expanded)
        self.log_toggle.setIcon(icon("down" if expanded else "chevron"))

    def _navigate(self, index: int):
        self.pages.setCurrentIndex(index)
        self.program.action_bar.setVisible(index == 0)
        titles = [
            ("固件烧录", "选择固件，一键完成烧录与校验。"),
            ("内存读写", "按地址读取、检查与写入 Flash 或 RAM。"),
            ("擦除工具", "选择擦除范围，核对边界后执行。"),
            ("设备与控制", "查看目标状态、内存布局与运行控制。"),
        ]
        self.page_title.setText(titles[index][0])
        self.page_description.setText(titles[index][1])

    def _wire(self):
        self.navigation.currentRowChanged.connect(self._navigate)
        self.connection.refresh_requested.connect(lambda: self.request("discover", {}))
        self.connection.connect_requested.connect(self._connect_device)
        self.connection.disconnect_requested.connect(lambda: self.request("disconnect", {}))
        for page in [self.program, self.memory, self.erase, self.device]:
            page.requested.connect(self.request)
        self.memory.export_requested.connect(self._export_memory)
        self.client.ready_changed.connect(self._ready_changed)
        self.client.busy_changed.connect(self._busy_changed)
        self.client.connection_changed.connect(self._connection_changed)
        self.client.result.connect(self._result)
        self.client.failed.connect(self._failed)
        self.client.progress.connect(self._progress)
        self.client.log.connect(self._append_log)

    def _ready_changed(self, ready: bool):
        self.backend_status.setText("●  后端已就绪" if ready else "○  后端已停止")
        self._update_enabled()
        if ready:
            self._append_log("INFO", "后端已就绪")
            self.request("discover", {})
        else:
            self.phase.setText("后端已停止，可点击重启后端")

    def _connection_changed(self, connected: bool):
        self.connected = connected
        if not connected:
            self.status.setText("未连接" + (" · 模拟模式" if self.client.demo else ""))
            self._device_info = {}
            self.device.detail.setText("未连接目标设备。")
            self.device.regions.setRowCount(0)
        self._update_enabled()

    def _busy_changed(self, busy: bool):
        if busy:
            self.progress.setRange(0, 0)
            self.phase.setText("正在执行…")
        else:
            self.progress.setRange(0, 100)
        self._update_enabled()

    def _update_enabled(self):
        available = self.client.ready and not self.client.busy and not self._confirming
        connected = available and self.connected
        for item in self.connection.inputs:
            item.setEnabled(available and not self.connected)
        self.connection.refresh.setEnabled(available and not self.connected)
        self.connection.connect_button.setEnabled(
            available and not self.connected and self.connection.probe.count() > 0
        )
        self.connection.disconnect_button.setEnabled(connected)
        self.connection.connect_button.setVisible(not self.connected)
        self.connection.disconnect_button.setVisible(self.connected)
        self.load_button.setEnabled(available and not self.connected)
        self.save_button.setEnabled(available)
        self.restart.setEnabled(not self.client.ready and not self.client.busy)
        self.restart.setVisible(not self.client.ready)
        self.cancel.setEnabled(self.client.busy)
        self.cancel.setVisible(self.client.busy)
        for page in [self.program, self.memory, self.erase, self.device]:
            page.setEnabled(available)
        self.program.action_bar.setEnabled(available)
        capabilities = set(self._device_info.get("capabilities", []))
        for item, capability in [
            (self.program.program, "program"),
            (self.program.verify, "verify"),
            (self.memory.read, "read"),
            (self.memory.write, "write"),
            (self.erase.erase_range, "erase_range"),
            (self.erase.erase_all, "erase_all"),
            *[(control, "control") for control in self.device.controls],
        ]:
            item.setEnabled(connected and capability in capabilities)
        self.device.refresh.setEnabled(connected)
        self.memory.export.setEnabled(available and bool(self.memory.model.raw))

    def _connect_device(self):
        try:
            self.request("connect", self.connection.config().to_dict())
        except (ToolError, ValueError, TypeError) as exc:
            self._show_error(str(exc))

    def request(self, command: str, params: dict):
        if self.client.busy or not self.client.ready or self._confirming:
            return
        try:
            source = params.get("source")
            if source == "program":
                params = self.program.params()
            elif source == "memory":
                params = self.memory.write_params()
            elif source == "erase_range":
                params = {
                    "kind": "erase_range",
                    "address": number(self.erase.address.text(), "擦除地址"),
                    "length": number(self.erase.length.text(), "擦除长度"),
                }
            elif command == "read":
                params = {
                    "address": number(self.memory.address.text(), "读取地址"),
                    "length": number(self.memory.length.text(), "读取长度"),
                }
            if self.client.submit(command, params):
                self._append_log("INFO", f"开始任务：{command}")
        except (ToolError, ValueError, TypeError) as exc:
            self._show_error(str(exc))

    def _progress(self, phase: str, value: int):
        self.phase.setText(phase)
        self.progress.setRange(0, 100)
        self.progress.setValue(value)

    def _result(self, command: str, data: dict):
        self.progress.setValue(100)
        self.phase.setText(f"完成 · {data.get('elapsed', 0):.2f} s")
        if command == "discover":
            self.phase.setText("就绪 · 等待操作")
            self.progress.setValue(0)
            self.connection.set_discovery(data["probes"], data["targets"])
            self._append_log("INFO", f"发现 {len(data['probes'])} 个 CMSIS-DAP 探针")
            if not self._restored_settings:
                self._restored_settings = True
                if self._startup_profile:
                    self._load_profile(self._startup_profile)
                elif Path(self._settings_path).exists():
                    self._load_profile(self._settings_path)
        elif command in {"connect", "info"}:
            self._device_info = data
            self.device.show_info(data)
            self._show_state(data["state"])
            self._append_log("INFO", f"{data['target']} · {data['backend']} · {data['state']}")
        elif command == "inspect":
            self.phase.setText(f"镜像已解析 · {data.get('elapsed', 0):.2f} s")
            self.program.show_summary(data)
            self._append_log("INFO", f"镜像解析完成：{data['name']}，{data['size']:,} 字节")
        elif command == "prepare":
            if data["kind"] == "program":
                self.program.show_summary(data)
                self._append_log("INFO", f"固件检查通过：{data['name']}，{data['size']:,} 字节，开始烧录")
                self.request("execute", {"token": data["token"]})
            else:
                self._confirm_plan(data)
        elif command == "read":
            raw = base64.b64decode(data["data"], validate=True)
            self.memory.model.set_data(data["address"], raw)
            self.memory.read_summary.setText(
                f"0x{data['address']:08X} 起，共 {len(raw):,} 字节 · "
                f"表格最多预览前 64 KiB\nSHA256：{data['sha256']}"
            )
            self._append_log("INFO", f"读取完成：0x{data['address']:08X}，{len(raw):,} 字节")
        else:
            if data.get("message"):
                self._append_log("WARNING" if data.get("warning") else "INFO", data["message"])
            if data.get("state"):
                self._show_state(data["state"])
            if data.get("warning"):
                QMessageBox.warning(self, "操作完成但状态未确认", data["message"])
        self._update_enabled()

    def _show_state(self, state: str):
        if not self.connected:
            return
        info = self._device_info
        self.status.setText(
            f"已连接 · {info.get('target', '')} · {state} · "
            f"{self.connection.frequency.currentText()}" + (" · 模拟模式" if self.client.demo else "")
        )
        if info:
            info["state"] = state
            self.device.show_info(info)

    def _confirm_plan(self, plan: dict):
        self._confirming = True
        self._update_enabled()
        try:
            confirmed = self.confirm_plan(plan)
        finally:
            self._confirming = False
            self._update_enabled()
        if confirmed:
            self.request("execute", {"token": plan["token"]})
        else:
            self.request("discard", {})
            self._append_log("INFO", "已放弃操作预览，未写入或擦除")

    def confirm_plan(self, plan: dict) -> bool:
        """Review actual ranges, not only the original unaligned user request."""
        titles = {
            "program": "确认烧录",
            "write": "确认按地址写入",
            "erase_range": "确认范围擦除",
            "erase_all": "确认全片擦除",
        }
        dialog = QDialog(self)
        dialog.setWindowTitle(titles[plan["kind"]])
        dialog.resize(720, 500)
        layout = QVBoxLayout(dialog)
        layout.addWidget(
            QLabel(
                f"目标：{self._device_info.get('target', '')}\n探针：{self._device_info.get('probe_id', '')}"
            )
        )
        lines = []
        if "segments" in plan:
            lines.extend(
                [
                    f"文件 / 数据：{plan['name']}",
                    f"写入：{plan['size']:,} 字节",
                    f"SHA256：{plan['sha256']}",
                    "",
                    "写入地址段：",
                ]
            )
            lines.extend(self._format_ranges(plan["segments"]))
            lines += ["", "写入后执行逐字节读回校验。"]
        if plan.get("erase_ranges"):
            lines += ["", f"实际涉及擦除范围（{plan['erase_bytes']:,} 字节）："]
            lines.extend(self._format_ranges(plan["erase_ranges"]))
        if plan["kind"] in {"program", "write"}:
            if plan.get("memory_kind") == "flash":
                lines += [
                    "",
                    "未覆盖字节："
                    + ("先读取并在擦写后恢复" if plan["preserve"] else "可能被擦为 0xFF，不保留"),
                ]
            lines += ["完成后：" + ("复位运行" if plan["run_after"] else "保持暂停")]
            if plan.get("reset_before"):
                lines += ["写入前：复位并暂停目标"]
        else:
            lines += ["", "上述范围内的数据会被删除，擦除后保持暂停。"]
            if plan["kind"] == "erase_range":
                lines += ["未对齐的地址范围已扩展到完整擦除块，请核对边界。"]
            else:
                lines += ["配置区的实际影响由芯片算法决定。此操作不是 Recover 解锁。"]
        lines += ["", "写入/擦除开始后取消可能留下不完整内容。"]
        details = QPlainTextEdit("\n".join(lines))
        details.setReadOnly(True)
        layout.addWidget(details, 1)
        if self.client.demo:
            layout.addWidget(description("当前为模拟模式，本操作不访问硬件。"))
        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel
        )
        buttons.button(QDialogButtonBox.StandardButton.Ok).setText("确认执行")
        buttons.button(QDialogButtonBox.StandardButton.Cancel).setText("取消")
        buttons.button(QDialogButtonBox.StandardButton.Cancel).setDefault(True)
        buttons.accepted.connect(dialog.accept)
        buttons.rejected.connect(dialog.reject)
        layout.addWidget(buttons)
        return dialog.exec() == QDialog.DialogCode.Accepted

    @staticmethod
    def _format_ranges(ranges: list[dict]) -> list[str]:
        return [
            f"  0x{r['address']:08X} — 0x{r['address'] + r['length'] - 1:08X}   ({r['length']:,} 字节)"
            for r in ranges
        ]

    def _failed(self, command: str, message: str, cancelled: bool):
        self.progress.setValue(0)
        self.phase.setText("已取消" if cancelled else "任务失败")
        if command in {"execute", "control"}:
            self._show_state("状态待确认")
        self._append_log("WARNING" if cancelled else "ERROR", message)
        if not cancelled:
            self._show_error(message, log=False)

    def _show_error(self, message: str, log=True):
        if log:
            self._append_log("ERROR", message)
        QMessageBox.warning(self, "操作提示", message)

    def _append_log(self, level: str, message: str):
        timestamp = datetime.now().strftime("%H:%M:%S.%f")[:-3]
        self.log_view.appendPlainText(f"{timestamp} [{level}] {message}")
        first_line = message.splitlines()[0] if message else ""
        self.log_summary.setText(first_line[:60] + ("…" if len(first_line) > 60 else ""))
        self.log_summary.setToolTip(message)
        if level == "ERROR":
            self.log_toggle.setChecked(True)
            self._toggle_log()

    def _profile_data(self) -> dict:
        return {
            "connection": self.connection.raw_config(),
            "program": {
                "path": self.program.path.text(),
                "base_address": self.program.base.text(),
                "preserve": self.program.preserve.isChecked(),
                "run_after": self.program.run_after.isChecked(),
                "reset_before": self.program.reset_before.isChecked(),
            },
            "memory": {"address": self.memory.address.text(), "length": self.memory.length.text()},
            "erase": {"address": self.erase.address.text(), "length": self.erase.length.text()},
        }

    def _load_profile(self, path: str):
        try:
            data = load_profile(path)
            self.connection.apply_config(data.get("connection", {}))
            program = data.get("program", {})
            self.program.path.setText(str(program.get("path", "")))
            self.program.base.setText(str(program.get("base_address", "0x00000000")))
            self.program.preserve.setChecked(bool(program.get("preserve", True)))
            self.program.run_after.setChecked(bool(program.get("run_after", True)))
            self.program.reset_before.setChecked(bool(program.get("reset_before", True)))
            for key, page in [("memory", self.memory), ("erase", self.erase)]:
                values = data.get(key, {})
                page.address.setText(str(values.get("address", "0x00000000")))
                page.length.setText(str(values.get("length", "0x100" if key == "memory" else "0x1000")))
            self._append_log("INFO", f"已加载配置：{path}（不会自动连接或执行操作）")
        except (OSError, ValueError, TypeError, AttributeError, ToolError) as exc:
            self._append_log("ERROR", f"加载配置失败：{exc}")

    def _load_profile_dialog(self):
        path, _ = QFileDialog.getOpenFileName(self, "加载项目配置", "", "项目配置 (*.json)")
        if path:
            self._load_profile(path)

    def _save_profile_dialog(self):
        path, _ = QFileDialog.getSaveFileName(
            self, "保存项目配置", "daplink-project.json", "项目配置 (*.json)"
        )
        if path:
            try:
                save_profile(path, self._profile_data())
                self._append_log("INFO", f"已保存配置：{path}")
            except OSError as exc:
                self._show_error(str(exc))

    def _export_memory(self):
        path, _ = QFileDialog.getSaveFileName(
            self, "导出完整读取结果", f"memory_{self.memory.model.address:08X}.bin", "BIN 文件 (*.bin)"
        )
        if path:
            try:
                Path(path).write_bytes(self.memory.model.raw)
                self._append_log("INFO", f"已导出 {len(self.memory.model.raw):,} 字节：{path}")
            except OSError as exc:
                self._show_error(str(exc))

    def _save_log(self):
        path, _ = QFileDialog.getSaveFileName(
            self, "保存当前日志", "daplink-session.log", "日志 (*.log *.txt)"
        )
        if path:
            try:
                Path(path).write_text(self.log_view.toPlainText(), encoding="utf-8")
            except OSError as exc:
                self._show_error(str(exc))

    def dragEnterEvent(self, event):
        urls = event.mimeData().urls()
        if (
            not self.client.busy
            and not self._confirming
            and len(urls) == 1
            and urls[0].isLocalFile()
            and urls[0].toLocalFile().lower().endswith(FIRMWARE_SUFFIXES)
        ):
            event.acceptProposedAction()

    def dropEvent(self, event):
        if self.client.busy or self._confirming:
            return
        urls = event.mimeData().urls()
        if len(urls) != 1 or not urls[0].isLocalFile():
            return
        path = urls[0].toLocalFile()
        if not path.lower().endswith(FIRMWARE_SUFFIXES):
            return
        if self.navigation.currentRow() == 1 and path.lower().endswith(".bin"):
            self.memory.file.setText(path)
            self.memory.write_source.setCurrentIndex(1)
            self.memory.tabs.setCurrentIndex(1)
        else:
            self.program.set_path(path)
            self.navigation.setCurrentRow(0)
        self._append_log("INFO", f"已选择文件：{path}（未执行写入）")
        event.acceptProposedAction()

    def closeEvent(self, event):
        if self.client.busy or self._confirming:
            self._show_error("任务正在执行。请先等待完成或点击取消任务，安全结束后再关闭窗口。")
            event.ignore()
            return
        try:
            save_profile(self._settings_path, self._profile_data())
        except OSError:
            pass
        if not self.client.shutdown():
            self._show_error("后端仍在释放探针，请稍后再关闭。")
            event.ignore()
            return
        event.accept()
