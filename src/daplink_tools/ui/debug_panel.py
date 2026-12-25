"""The device page's debug service (docs/debug-api.md#界面): the GDB remote port, and the OpenOCD console.

Like the other pages these widgets never talk to the worker: MainWindow sends gdb_start, gdb_stop and
openocd_command and passes the snapshots and output here.
"""

from __future__ import annotations

import json
from datetime import datetime

from PySide6.QtCore import QEvent, Qt, QTimer, Signal
from PySide6.QtGui import QGuiApplication
from PySide6.QtWidgets import QCheckBox, QFrame, QHBoxLayout, QLabel, QPlainTextEdit, QVBoxLayout

from daplink_tools.core.models import ToolError

from . import icons
from .widgets import Pill, button, divider, label, line_edit, mono_font, set_prop

DEFAULT_PORT = 3333
STATES = {
    "stopped": ("未启动", "neutral"),
    "listening": ("监听中", "accent"),
    "attached": ("GDB 已连接", "success"),
    "error": ("已结束", "danger"),
}
REASONS = {
    "disconnect": "目标已断开，GDB 服务已停止",
    "transport_error": "探针连接中断，GDB 服务已停止",
    "server_exit": "GDB 服务意外结束",
    "process_exit": "OpenOCD 已退出，GDB 服务已停止",
    "worker_exit": "后端已停止，GDB 服务已结束",
}


def local_clock(value: str) -> str:
    """``15:02:11`` from a UTC ISO time (``Z`` or an offset); the text itself when it is not one."""
    try:
        moment = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return str(value or "")
    return moment.astimezone().strftime("%H:%M:%S")


def cortex_debug(port: int, executable: str) -> str:
    """A VS Code Cortex-Debug launch configuration that attaches to this port."""
    config = {
        "name": "DAPLink Tools (GDB)",
        "type": "cortex-debug",
        "request": "attach",
        "servertype": "external",
        "gdbTarget": f"localhost:{port}",
        "executable": executable or "${workspaceFolder}/build/zephyr/zephyr.elf",
        "cwd": "${workspaceFolder}",
    }
    return json.dumps(config, ensure_ascii=False, indent=2)


class GdbCard(QFrame):
    """GDB service: start and stop, port, local-only, clients and how to connect."""

    start_requested = Signal(dict)
    stop_requested = Signal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setProperty("card", True)
        self.snapshot: dict = {"state": "stopped", "owner": "tool"}
        self.executable = ""
        layout = QVBoxLayout(self)
        layout.setContentsMargins(20, 18, 20, 18)
        layout.setSpacing(12)

        head = QHBoxLayout()
        head.setSpacing(10)
        head.addWidget(label("调试服务", "title"))
        self.state_pill = Pill("未启动", "neutral")
        head.addWidget(self.state_pill)
        head.addStretch(1)
        self.start_button = button("启动 GDB 服务", self._toggle, variant="primary", icon_name="play")
        head.addWidget(self.start_button)
        layout.addLayout(head)
        layout.addWidget(
            label(
                "在当前连接上提供 GDB 远程端口，供 arm-none-eabi-gdb、VS Code Cortex-Debug 等调试器连接，"
                "不另开程序占用探针。",
                "muted",
                wrap=True,
            )
        )

        row = QHBoxLayout()
        row.setSpacing(8)
        row.addWidget(label("端口", "field"))
        self.port = line_edit(str(DEFAULT_PORT), mono=True, width=72)
        self.port.setToolTip("1024–65535；填 0 时自动选择空闲端口")
        self.port.textChanged.connect(lambda _: self._show_connect())
        row.addWidget(self.port)
        row.addSpacing(10)
        self.local_only = QCheckBox("只允许本机连接")
        self.local_only.setChecked(True)
        self.local_only.setToolTip("GDB 能读写目标的全部内存；不建议对网络开放")
        row.addWidget(self.local_only)
        row.addStretch(1)
        layout.addLayout(row)
        self.status = label("", "secondary", wrap=True)
        self.status.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        layout.addWidget(self.status)
        layout.addWidget(divider())

        connect = QHBoxLayout()
        connect.setSpacing(8)
        connect.addWidget(label("连接方式", "field"))
        self.command = QLabel()
        self.command.setFont(mono_font())
        self.command.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        connect.addWidget(self.command, 1)
        self.copy_command = button(
            "复制",
            lambda: self._copy(self.command.text(), self.copy_command),
            variant="ghost",
            icon_name="copy",
        )
        self.copy_command.setToolTip("复制 GDB 命令")
        connect.addWidget(self.copy_command)
        self.copy_launch = button(
            "复制 Cortex-Debug 配置",
            lambda: self._copy(cortex_debug(self._port_for_text(), self.executable), self.copy_launch),
            variant="ghost",
            icon_name="copy",
        )
        self.copy_launch.setToolTip("VS Code launch.json 的一项（servertype: external）；ELF 路径按需修改")
        connect.addWidget(self.copy_launch)
        layout.addLayout(connect)
        self.note = label(
            "服务运行期间由 GDB 独占目标：烧录、读写内存、RTT 采集和变量采样暂不可用，停止服务后恢复。"
            "客户端连接时目标暂停，最后一个客户端断开后恢复运行。",
            "muted",
            wrap=True,
        )
        layout.addWidget(self.note)
        self._copied = QTimer(self)
        self._copied.setSingleShot(True)
        self._copied.timeout.connect(self._restore_copy_text)
        self.set_snapshot(self.snapshot)

    # --- input ---------------------------------------------------------------------------------

    def params(self) -> dict:
        """Parameters for gdb_start; raises ToolError with a message for the operator."""
        text = self.port.text().strip()
        try:
            port = int(text)
        except ValueError as exc:
            raise ToolError("GDB 端口请填写 1024–65535 之间的整数，或 0 表示自动选择") from exc
        if not (port == 0 or 1024 <= port <= 65535):
            raise ToolError("GDB 端口请填写 1024–65535 之间的整数，或 0 表示自动选择")
        return {"port": port, "local_only": self.local_only.isChecked()}

    def _toggle(self) -> None:
        if self.running:
            self.stop_requested.emit()
            return
        try:
            params = self.params()
        except ToolError as exc:
            self.status.setText(str(exc))
            set_level(self.status, "danger")
            return
        self.start_requested.emit(params)

    def set_executable(self, *paths: str) -> None:
        """For the Cortex-Debug snippet: the first ELF among the program page's firmware and the terminal's ELF.

        A HEX on the program page (such as a merged image) leaves the terminal's ELF to be used.
        """
        candidates = (path.strip() for path in paths if path)
        elf = next((path for path in candidates if path.lower().endswith((".elf", ".axf"))), "")
        self.executable = elf.replace("\\", "/")

    # --- state ---------------------------------------------------------------------------------

    @property
    def running(self) -> bool:
        return self.snapshot.get("owner") == "gdb"

    def set_snapshot(self, snapshot: dict) -> None:
        self.snapshot = dict(snapshot)
        state = self.snapshot.get("state", "stopped")
        clients = self.snapshot.get("clients") or []
        text, level = STATES.get(state, (state, "neutral"))
        if state == "attached" and len(clients) > 1:
            text = f"{len(clients)} 个 GDB 已连接"
        self.state_pill.set_state(text, level)
        running = self.running
        self.start_button.setText("停止 GDB 服务" if running else "启动 GDB 服务")
        # The icon colour follows the variant: white on the primary fill, grey on a plain button.
        icons.rebind(
            self.start_button, "stop" if running else "play", "text_secondary" if running else "accent_text"
        )
        set_prop(self.start_button, "variant", "" if running else "primary")
        self.port.setEnabled(not running)
        self.local_only.setEnabled(not running)
        self._show_status()
        self._show_connect()

    def _show_status(self) -> None:
        snapshot = self.snapshot
        state = snapshot.get("state", "stopped")
        address = f"{snapshot.get('address')}:{snapshot.get('port')}"
        level = "secondary"
        if state == "listening":
            sessions = int(snapshot.get("sessions") or 0)
            text = f"监听 {address}，等待 GDB 连接" + (f"；本次已连接过 {sessions} 次" if sessions else "")
        elif state == "attached":
            peers = [
                f"{client.get('peer') or '客户端'}（{local_clock(client.get('since', ''))} 起）"
                for client in snapshot.get("clients") or []
            ]
            text = f"监听 {address}；已连接：{'、'.join(peers)}"
        elif state == "error":
            text = snapshot.get("error") or REASONS.get(snapshot.get("reason", ""), "GDB 服务已结束")
            level = "danger"
        else:
            text = REASONS.get(snapshot.get("reason", ""), "未启动。")
        self.status.setText(text)
        set_level(self.status, level)

    def _port_for_text(self) -> int:
        if self.running and self.snapshot.get("port"):
            return int(self.snapshot["port"])
        try:
            return int(self.port.text().strip())
        except ValueError:
            return DEFAULT_PORT

    def _show_connect(self) -> None:
        port = self._port_for_text()
        shown = str(port) if port else "<启动后显示>"
        self.command.setText(f"target extended-remote localhost:{shown}")
        ready = bool(port)
        self.copy_command.setEnabled(ready)
        self.copy_launch.setEnabled(ready)

    def set_available(self, enabled: bool, reason: str = "") -> None:
        """Whether the button can act now; ``reason`` says why not."""
        self.start_button.setEnabled(enabled)
        self.start_button.setToolTip(reason)

    def _copy(self, text: str, source) -> None:
        QGuiApplication.clipboard().setText(text)
        self._copied_button = source
        self._copied_text = source.text()
        source.setText("已复制")
        self._copied.start(1500)

    def _restore_copy_text(self) -> None:
        source = getattr(self, "_copied_button", None)
        if source is not None:
            source.setText(self._copied_text)
            self._copied_button = None

    # --- project settings ---------------------------------------------------------------------

    def config_data(self) -> dict:
        return {"gdb_port": self.port.text().strip(), "gdb_local_only": self.local_only.isChecked()}

    def apply_config(self, data) -> None:
        if not isinstance(data, dict) or self.running:
            return
        port = data.get("gdb_port")
        if isinstance(port, (str, int)) and not isinstance(port, bool) and str(port).strip():
            self.port.setText(str(port).strip())
        if isinstance(data.get("gdb_local_only"), bool):
            self.local_only.setChecked(data["gdb_local_only"])


def set_level(widget: QLabel, level: str) -> None:
    set_prop(widget, "role", level)


class OpenOcdConsole(QFrame):
    """The OpenOCD process output and a command line (openocd_command), shown with the OpenOCD backend."""

    command_requested = Signal(str)
    MAX_LINES = 2000

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setProperty("card", True)
        self.history: list[str] = []
        self._history_at = 0
        layout = QVBoxLayout(self)
        layout.setContentsMargins(20, 18, 20, 18)
        layout.setSpacing(10)
        head = QHBoxLayout()
        head.addWidget(label("OpenOCD 控制台", "title"))
        self.state_pill = Pill("未运行", "neutral")
        head.addWidget(self.state_pill)
        head.addStretch(1)
        self.clear_button = button("清空", lambda: self.output.clear(), variant="ghost", icon_name="trash")
        head.addWidget(self.clear_button)
        layout.addLayout(head)
        self.output = QPlainTextEdit()
        self.output.setReadOnly(True)
        self.output.setFont(mono_font())
        self.output.setMaximumBlockCount(self.MAX_LINES)
        self.output.setMinimumHeight(180)
        self.output.setPlaceholderText("OpenOCD 的输出和命令结果显示在这里。")
        layout.addWidget(self.output)
        row = QHBoxLayout()
        row.setSpacing(8)
        self.input = line_edit(mono=True, placeholder="Tcl 命令，例如 flash banks、reg、mdw 0x20000000 4")
        self.input.returnPressed.connect(self._send)
        self.input.installEventFilter(self)
        row.addWidget(self.input, 1)
        self.send_button = button("执行", self._send, variant="primary", icon_name="send")
        row.addWidget(self.send_button)
        layout.addLayout(row)
        layout.addWidget(
            label(
                "专家操作：命令直接交给 OpenOCD 执行，与 GDB 服务同时可用；输入 shutdown 会结束进程。",
                "muted",
                wrap=True,
            )
        )

    def eventFilter(self, watched, event) -> bool:  # noqa: N802
        if watched is self.input and event.type() == QEvent.Type.KeyPress and self.history:
            if event.key() == Qt.Key.Key_Up:
                self._history_at = max(0, self._history_at - 1)
                self.input.setText(self.history[self._history_at])
                return True
            if event.key() == Qt.Key.Key_Down:
                self._history_at = min(len(self.history), self._history_at + 1)
                self.input.setText(
                    self.history[self._history_at] if self._history_at < len(self.history) else ""
                )
                return True
        return super().eventFilter(watched, event)

    def _send(self) -> None:
        command = self.input.text().strip()
        if not command or not self.send_button.isEnabled():
            return
        if not self.history or self.history[-1] != command:
            self.history = (self.history + [command])[-50:]
        self._history_at = len(self.history)
        self.input.clear()
        self.append(f"> {command}")
        self.command_requested.emit(command)

    def append(self, text: str) -> None:
        self.output.appendPlainText(text)

    def add_output(self, event: dict) -> None:
        """An ``openocd_output`` event: lines with their time."""
        for line in event.get("lines") or []:
            self.append(str(line.get("text", "")))
        if event.get("dropped"):
            self.append(f"…（跳过 {event['dropped']} 行）")

    def command_done(self, result: dict) -> None:
        output = str(result.get("output") or "").rstrip("\n")
        if output:
            self.append(output)
        if result.get("code"):
            self.append("（命令返回错误）")
        elif not output:
            self.append("（完成，无输出）")

    def set_state(self, state: str) -> None:
        text, level = {
            "starting": ("启动中", "accent"),
            "running": ("运行中", "success"),
            "stopping": ("正在停止", "warning"),
            "stopped": ("已停止", "neutral"),
            "exited": ("已退出", "danger"),
        }.get(state, (state or "未运行", "neutral"))
        self.state_pill.set_state(text, level)

    def set_enabled(self, enabled: bool) -> None:
        self.input.setEnabled(enabled)
        self.send_button.setEnabled(enabled)
