from __future__ import annotations

import codecs
import json
import sys
import uuid

from PySide6.QtCore import QObject, QProcess, QProcessEnvironment, Signal


def worker_command(demo: bool, scenario: str = "") -> tuple[str, list[str]]:
    """Start the worker through the app entry point; a frozen build has no ``python -m``.

    ``scenario`` chooses which simulated probes ``--demo`` offers (backends/demo.py); empty: the default.
    """
    flags = ["--worker", *(["--demo"] if demo else [])]
    if demo and scenario:
        flags += ["--demo-scenario", scenario]
    if getattr(sys, "frozen", False):
        return sys.executable, flags
    return sys.executable, ["-m", "daplink_tools", *flags]


class WorkerClient(QObject):
    ready_changed = Signal(bool)
    busy_changed = Signal(bool)
    connection_changed = Signal(bool)
    result = Signal(str, dict)
    # The whole error event (code, details, …) for the command, just before ``failed`` for the same error.
    error_detail = Signal(str, dict)
    failed = Signal(str, str, bool)
    log = Signal(str, str)
    progress = Signal(str, int)
    rtt_event = Signal(dict)
    watch_event = Signal(dict)
    # serial_* events, and results and errors of serial_* requests (docs/serial-api.md#调度).
    serial_event = Signal(dict)
    flow_event = Signal(dict)  # flow_step of the running flow_run (docs/flow-api.md)
    debug_event = Signal(dict)  # gdb_* and openocd_* (docs/debug-api.md)

    def __init__(self, demo: bool = False, parent=None, scenario: str = ""):
        super().__init__(parent)
        self.demo = demo
        self.scenario = scenario
        self.ready = False
        self.busy = False
        self._active: tuple[str, str] | None = None
        self._stdout = bytearray()
        self._scan_offset = 0
        self._stderr_decoder = codecs.getincrementaldecoder("utf-8")("replace")
        self.process = QProcess(self)
        self.process.setProcessChannelMode(QProcess.ProcessChannelMode.SeparateChannels)
        env = QProcessEnvironment.systemEnvironment()
        env.insert("PYTHONIOENCODING", "utf-8")
        env.insert("PYTHONUNBUFFERED", "1")
        self.process.setProcessEnvironment(env)
        self.process.readyReadStandardOutput.connect(self._read_stdout)
        self.process.readyReadStandardError.connect(self._read_stderr)
        self.process.finished.connect(self._finished)
        self.process.errorOccurred.connect(self._process_error)

    def start(self) -> None:
        if self.process.state() != QProcess.ProcessState.NotRunning:
            return
        self._stdout.clear()
        self._scan_offset = 0
        self._stderr_decoder.reset()
        self.process.start(*worker_command(self.demo, self.scenario))

    def _write(self, data: dict) -> None:
        self.process.write((json.dumps(data, ensure_ascii=False) + "\n").encode("utf-8"))

    def submit(self, command: str, params: dict | None = None) -> bool:
        if not self.ready or self.busy:
            return False
        task_id = uuid.uuid4().hex
        self._active = task_id, command
        self.busy = True
        self.busy_changed.emit(True)
        self._write({"id": task_id, "command": command, "params": params or {}})
        return True

    def serial_request(self, command: str, params: dict | None = None) -> str | None:
        """Send a serial_* request beside the foreground task; its answer arrives on ``serial_event``.

        Returns the request ID, or None when the worker is not ready.
        """
        if not self.ready:
            return None
        task_id = uuid.uuid4().hex
        self._write({"id": task_id, "command": command, "params": params or {}})
        return task_id

    def cancel(self) -> None:
        if self._active:
            self._write({"command": "cancel", "target_id": self._active[0]})
            self.log.emit("INFO", "已请求取消，等待当前底层操作安全完成…")

    def _read_stdout(self) -> None:
        self._stdout.extend(bytes(self.process.readAllStandardOutput()))
        while True:
            newline = self._stdout.find(b"\n", self._scan_offset)
            if newline < 0:
                self._scan_offset = len(self._stdout)
                break
            line = bytes(self._stdout[:newline])
            del self._stdout[: newline + 1]
            self._scan_offset = 0
            try:
                event = json.loads(line.decode("utf-8"))
                self._event(event)
            except (ValueError, KeyError, TypeError) as exc:
                self.log.emit("ERROR", f"工作进程协议异常：{exc}")

    def _event(self, event: dict) -> None:
        kind = event.get("event")
        if isinstance(kind, str) and kind.startswith("rtt_"):
            # Persistent stream events are independent of the active finite command ID.
            self.rtt_event.emit(event)
        elif isinstance(kind, str) and kind.startswith("watch_"):
            self.watch_event.emit(event)
        elif isinstance(kind, str) and kind.startswith("serial_"):
            self.serial_event.emit(event)
        elif kind in {"result", "error"} and str(event.get("command", "")).startswith("serial_"):
            self.serial_event.emit(event)  # Serial requests run beside the foreground task.
        elif kind == "flow_step":
            self.flow_event.emit(event)
        elif isinstance(kind, str) and kind.startswith(("gdb_", "openocd_")):
            if kind == "openocd_state" and event.get("state") == "exited":
                self.connection_changed.emit(False)
            self.debug_event.emit(event)
        elif kind == "ready":
            if event.get("protocol") != 1:
                self.log.emit("ERROR", "工作进程协议版本不匹配")
                return
            self.ready = True
            self.ready_changed.emit(True)
        elif kind == "log":
            self.log.emit(event.get("level", "INFO"), event.get("message", ""))
        elif kind == "progress" and self._active and event.get("id") == self._active[0]:
            self.progress.emit(event["phase"], event["value"])
        elif kind in {"result", "error"} and self._active and event.get("id") == self._active[0]:
            command = self._active[1]
            self._active, self.busy = None, False
            self.connection_changed.emit(event.get("connected", False))
            self.busy_changed.emit(False)
            if kind == "result":
                data = event["result"]
                data["elapsed"] = event.get("elapsed", 0)
                self.result.emit(command, data)
            else:
                self.error_detail.emit(command, dict(event))
                self.failed.emit(command, event["message"], event.get("cancelled", False))

    def _read_stderr(self) -> None:
        text = self._stderr_decoder.decode(bytes(self.process.readAllStandardError()))
        if text.strip():
            self.log.emit("DEBUG", text.rstrip())

    def _process_error(self, error) -> None:
        if error == QProcess.ProcessError.FailedToStart:
            self._finished(-1, QProcess.ExitStatus.CrashExit)

    def _finished(self, code: int, status) -> None:
        self._read_stdout()
        self._read_stderr()
        self.ready, self.busy = False, False
        self.ready_changed.emit(False)
        self.connection_changed.emit(False)
        self.busy_changed.emit(False)
        if self._active:
            command = self._active[1]
            self._active = None
            self.failed.emit(
                command, f"工作进程退出（{code}），设备状态未确认。可重启后端后重新连接。", False
            )

    def shutdown(self) -> bool:
        if self.busy:
            return False
        if self.process.state() != QProcess.ProcessState.NotRunning:
            self._write({"id": "shutdown", "command": "shutdown"})
            self.process.closeWriteChannel()
            return self.process.waitForFinished(3000)
        return True
