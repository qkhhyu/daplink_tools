"""The worker's serial ports (docs/serial-api.md): commands, the port list and at most four sessions.

Commands arrive on the worker's serial command thread; flows use the same sessions from the target
thread. ``_lock`` keeps opening and closing of one port name in order.
"""

from __future__ import annotations

import base64
import binascii
import threading
import time
from typing import Callable

from daplink_tools.core.models import ToolError

from . import ALREADY_OPEN, IN_USE, IO_ERROR, LIMIT, NOT_OPEN, PORT_BUSY, PORT_NOT_FOUND
from .config import SerialConfig
from .ports import (
    READ_TIMEOUT,
    device_of,
    driver_status,
    match_probe,
    natural_key,
    open_serial,
    require_driver,
)
from .session import MAX_SEND, SerialSession

MAX_PORTS = 4
ACTIVE = ("open", "disconnected")


class SerialManager:
    def __init__(
        self,
        emit: Callable[[dict], None],
        *,
        simulated=None,
        lister: Callable[[], list[dict]] | None = None,
        opener: Callable | None = None,
        clock: Callable[[], float] = time.monotonic,
    ):
        """``simulated`` is the demo target's UART (backends/demo_uart.py): then only SIM-UART0 exists.
        ``lister`` and ``opener`` replace pyserial in tests."""
        self.emit, self.simulated, self.clock = emit, simulated, clock
        self._lister = lister
        self._open_port = opener or open_serial
        self.sessions: dict[str, SerialSession] = {}
        self.probes: list[dict] = []
        self._lock = threading.RLock()

    # --- ports ------------------------------------------------------------------------------------

    def set_probes(self, probes: list[dict]) -> None:
        """Probes of the latest discover, for matching virtual serial ports to their probe."""
        self.probes = [dict(probe) for probe in probes if isinstance(probe, dict)]

    def _driver(self) -> dict:
        status = driver_status()
        if self.simulated is not None and status["state"] != "available":
            return {"state": "available", "version": None, "code": None, "message": ""}
        return status

    def _list(self) -> list[dict]:
        if self.simulated is not None:
            return [self.simulated.entry()]
        if self._lister is not None:
            return [dict(entry) for entry in self._lister()]
        from .ports import system_ports

        return system_ports()

    def _entry(self, name: str) -> dict | None:
        try:
            return next((entry for entry in self._list() if entry["port"] == name), None)
        except Exception:
            return None

    def ports(self) -> dict:
        driver = self._driver()
        entries = []
        if driver["state"] == "available":
            try:
                entries = self._list()
            except Exception as exc:
                raise ToolError(f"列出串口失败：{type(exc).__name__}: {exc}") from exc
        with self._lock:
            active = {name for name, session in self.sessions.items() if session.state in ACTIVE}
        for entry in entries:
            entry["probe"] = match_probe(entry.get("serial_number"), self.probes)
            entry["open"] = entry["port"] in active
        entries.sort(key=lambda entry: natural_key(entry["port"]))
        return {"driver": driver, "ports": entries}

    def _opener(self, name: str, config: SerialConfig):
        if self.simulated is not None:
            from daplink_tools.backends.demo_uart import PORT, SimulatedPort

            if name != PORT:
                raise ToolError(f"找不到串口 {name}", code=PORT_NOT_FOUND, details={"port": name})
            if self.simulated.opened:
                raise ToolError(f"{name} 被其它程序占用或拒绝访问", code=PORT_BUSY, details={"port": name})
            return SimulatedPort(self.simulated, config, READ_TIMEOUT)
        try:
            return self._open_port(name, config)
        except ToolError as exc:
            if exc.code == IO_ERROR and "://" not in name and self._entry(name) is None:
                raise ToolError(f"找不到串口 {name}", code=PORT_NOT_FOUND, details={"port": name}) from exc
            raise

    # --- commands ---------------------------------------------------------------------------------

    def dispatch(self, command: str, params: dict) -> dict:
        if not isinstance(params, dict):
            raise ToolError("串口命令参数必须是对象")
        if command == "serial_ports":
            return self.ports()
        if command == "serial_status":
            return self.status(params)
        if self.simulated is None:
            require_driver()
        if command == "serial_open":
            return self.open(params)
        if command == "serial_close":
            return self.close(params)
        if command == "serial_set":
            return self.change(params)
        if command == "serial_send":
            return self.send(params)
        if command == "serial_record":
            return self.record(params)
        raise ToolError(f"不支持的串口命令：{command}")

    @staticmethod
    def _name(params: dict) -> str:
        name = params.get("port")
        if not isinstance(name, str) or not name.strip() or len(name) > 256:
            raise ToolError("请指定串口名称，例如 COM3")
        return name

    def _session(self, params: dict) -> SerialSession:
        name = self._name(params)
        session = self.sessions.get(name)
        if session is None or session.state not in ACTIVE:
            state = session.state if session else "closed"
            raise ToolError(f"{name} 没有打开", code=NOT_OPEN, details={"port": name, "state": state})
        return session

    def open(self, params: dict) -> dict:
        settings = dict(params)
        name = self._name(settings)
        del settings["port"]
        config = SerialConfig.from_dict(settings)
        with self._lock:
            current = self.sessions.get(name)
            if current is not None and current.state in ACTIVE:
                raise ToolError(f"{name} 已经打开", code=ALREADY_OPEN, details={"port": name})
            if sum(session.state in ACTIVE for session in self.sessions.values()) >= MAX_PORTS:
                raise ToolError(f"最多同时打开 {MAX_PORTS} 个串口", code=LIMIT, details={"limit": MAX_PORTS})
            session = SerialSession(
                name,
                config,
                device_of(self._entry(name)),
                emit=self.emit,
                opener=self._opener,
                lister=self._list,
                clock=self.clock,
            )
            if current is not None:
                current.cleanup_record()  # Files of the previous opening that were not kept.
                del self.sessions[name]
            snapshot = session.open()
            self.sessions[name] = session
            return snapshot

    def close(self, params: dict, reason: str = "user") -> dict:
        name = self._name(params)
        with self._lock:
            session = self.sessions.get(name)
            if session is None:
                return self._never_opened(name)
            if session.in_use:
                raise ToolError(f"{name} 正被自动验证使用", code=IN_USE, details={"port": name})
            return session.close(reason)

    def _never_opened(self, name: str) -> dict:
        session = SerialSession(
            name, SerialConfig(), device_of(None), emit=self.emit, opener=self._opener, lister=self._list
        )
        return {**session.snapshot(), "stream_id": "", "device": device_of(self._entry(name))}

    def change(self, params: dict) -> dict:
        settings = dict(params)
        session = self._session(settings)
        del settings["port"]
        if not settings:
            raise ToolError("请指定要修改的设置")
        return session.change(settings)

    def send(self, params: dict) -> dict:
        session = self._session(params)
        if ("text" in params) == ("data_b64" in params) or set(params) - {"port", "text", "data_b64"}:
            raise ToolError("发送数据需要 text 或 data_b64 之一")
        if "data_b64" in params:
            value = params["data_b64"]
            if not isinstance(value, str) or len(value) > (MAX_SEND + 2) // 3 * 4:
                raise ToolError(f"data_b64 必须是不超过 {MAX_SEND} 字节的 Base64")
            try:
                raw = base64.b64decode(value, validate=True)
            except (binascii.Error, ValueError) as exc:
                raise ToolError(f"data_b64 不是有效的 Base64：{exc}") from exc
        else:
            text = params["text"]
            if not isinstance(text, str) or len(text) > MAX_SEND:
                raise ToolError(f"text 必须是不超过 {MAX_SEND} 个字符的字符串")
            raw = session.encode(text)
        return session.send(raw)

    def status(self, params: dict) -> dict:
        if "port" in params:
            name = self._name(params)
            session = self.sessions.get(name)
            return session.snapshot() if session else self._never_opened(name)
        with self._lock:
            sessions = sorted(self.sessions.values(), key=lambda session: natural_key(session.port))
        return {"ports": [session.snapshot() for session in sessions]}

    def record(self, params: dict) -> dict:
        name = self._name(params)
        if set(params) != {"port", "keep"} or not isinstance(params["keep"], bool):
            raise ToolError("serial_record 需要 port 和布尔参数 keep")
        session = self.sessions.get(name)
        if session is None:
            raise ToolError(f"{name} 没有记录文件", code=NOT_OPEN, details={"port": name, "state": "closed"})
        return session.record_keep(params["keep"])

    # --- flows ------------------------------------------------------------------------------------

    def use(self, name: str, settings: dict | None = None) -> tuple[SerialSession, bool]:
        """The session of ``name`` for a flow, opened with ``settings`` if it is not open; True when this
        call opened it. A port in use cannot be closed by serial_close until ``release``."""
        with self._lock:
            session = self.sessions.get(name)
            opened = session is None or session.state not in ACTIVE
            if opened:
                self.open({**(settings or {}), "port": name})
                session = self.sessions[name]
            session.in_use += 1
            return session, opened

    def release(self, session: SerialSession, close: bool) -> None:
        with self._lock:
            session.in_use = max(0, session.in_use - 1)
            if close and not session.in_use and session.state in ACTIVE:
                session.close("flow")

    def shutdown(self) -> None:
        with self._lock:
            sessions = list(self.sessions.values())
        for session in sessions:
            try:
                if session.state != "closed":
                    session.close("worker_exit")
            finally:
                session.cleanup_record()
