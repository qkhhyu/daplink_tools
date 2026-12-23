"""The GDB remote port on the worker's own session (docs/debug-api.md#gdb-服务).

The backend creates the server (``backend.gdb_server(port, local_only, ctx)``): pyOCD's GDBServer on the
open session, the simulated server in demo mode, or OpenOCD's own port. While it runs, the GDB client owns
the target (core/ownership.py) and this service only watches the server, every 200 ms from the worker's
idle loop, for clients that come and go and for its end. No Qt imports.
"""

from __future__ import annotations

import time
from datetime import datetime, timezone
from typing import Callable, Protocol

from daplink_tools.core.models import ToolError
from daplink_tools.core.ownership import GDB, TOOL

DEFAULT_PORT = 3333
SUPERVISE = 0.2  # Seconds between looks at the server's clients.
GDB_UNSUPPORTED = "GDB_UNSUPPORTED"
GDB_ALREADY_RUNNING = "GDB_ALREADY_RUNNING"
GDB_PORT_IN_USE = "GDB_PORT_IN_USE"
GDB_STOP_TIMEOUT = "GDB_STOP_TIMEOUT"
TARGET_IN_USE = "TARGET_IN_USE"
BUSY_NAMES = {"rtt": "RTT 采集", "watch": "变量采样"}
# The connection ends right after the service: a backend may then skip giving the port back.
CONNECTION_ENDS = {"disconnect", "worker_exit"}


def timestamp() -> str:
    """UTC with milliseconds and an explicit offset, which Python 3.10's fromisoformat reads."""
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


class GdbServer(Protocol):
    """What the service needs from a running server; see backends/demo_gdb.py for the simulated one."""

    port: int
    address: str

    def clients(self) -> list[dict]: ...  # [{"peer": "127.0.0.1:53122" | None, "since": time}]

    def sessions(self) -> int: ...  # Clients that connected since the start.

    def alive(self) -> bool: ...

    def error(self) -> str: ...

    def stop(self) -> None: ...  # Closes the port and every client; safe to call again.


def gdb_params(params: dict) -> tuple[int, bool]:
    """``port`` and ``local_only`` of gdb_start, checked."""
    if not isinstance(params, dict):
        raise ToolError("gdb_start 的参数须为对象")
    unknown = sorted(set(params) - {"port", "local_only"})
    if unknown:
        raise ToolError(f"未知的 GDB 服务参数：{'、'.join(unknown)}")
    port = params.get("port", DEFAULT_PORT)
    if isinstance(port, bool) or not isinstance(port, int) or not (port == 0 or 1024 <= port <= 65535):
        raise ToolError("GDB 端口须为 0（自动选择）或 1024–65535 之间的整数")
    local_only = params.get("local_only", True)
    if not isinstance(local_only, bool):
        raise ToolError("local_only 须为 true 或 false")
    return port, local_only


def listen_address(local_only: bool) -> str:
    return "127.0.0.1" if local_only else "0.0.0.0"


def require_free_port(port: int, local_only: bool) -> None:
    """Refuse a port another program listens on before a server that would share it binds it.

    pyOCD's listener sets SO_REUSEADDR, with which Windows lets a second program bind a port that is
    already taken; the check binds it exclusively for a moment instead. Port 0 lets the server choose.
    """
    if port == 0:
        return
    from daplink_tools.backends.demo_gdb import listen_socket, port_in_use

    try:
        sock = listen_socket(listen_address(local_only), port)
    except OSError as exc:
        if port_in_use(exc):
            raise ToolError(
                f"端口 {port} 已被其它程序占用，请换一个端口或选“自动”",
                code=GDB_PORT_IN_USE,
                details={"port": port},
            ) from exc
        raise ToolError(f"无法监听端口 {port}：{exc}", code=GDB_PORT_IN_USE, details={"port": port}) from exc
    sock.close()


def backend_name(backend) -> str:
    config = getattr(backend, "config", None)
    return str(getattr(config, "backend", "") or "pyocd")


class GdbService:
    def __init__(self, backend, emit: Callable[[dict], None] | None = None, clock=time.monotonic):
        self.backend = backend
        self._emit = emit or (lambda event: None)
        self._clock = clock
        self.server: GdbServer | None = None
        self.state = "stopped"
        self.reason = ""
        self.error = ""
        self.port: int | None = None
        self.address: str | None = None
        self.started_at: str | None = None
        self.backend_id = ""
        self._clients: list[dict] = []
        self._sessions = 0
        self._due: float | None = None

    @property
    def owner(self) -> str:
        return GDB if self.server is not None else TOOL

    @property
    def running(self) -> bool:
        return self.server is not None

    def snapshot(self) -> dict:
        return {
            "state": self.state,
            "backend": self.backend_id or backend_name(self.backend),
            "port": self.port,
            "address": self.address,
            "clients": [dict(client) for client in self._clients],
            "sessions": self._sessions,
            "started_at": self.started_at,
            "reason": self.reason,
            "error": self.error,
            "owner": self.owner,
            "time": timestamp(),
        }

    def _publish(self) -> dict:
        snapshot = self.snapshot()
        self._emit({"event": "gdb_state", **snapshot})
        return snapshot

    def status(self) -> dict:
        return self.snapshot()

    def start(self, params: dict, ctx, busy: dict[str, dict]) -> dict:
        """``busy`` holds the RTT and watch snapshots: the service starts only when both are stopped."""
        port, local_only = gdb_params(params)
        if not self.backend.connected:
            raise ToolError("请先连接目标设备")
        create = getattr(self.backend, "gdb_server", None)
        if create is None:
            raise ToolError(
                "当前后端不提供 GDB 服务",
                code=GDB_UNSUPPORTED,
                details={"backend": backend_name(self.backend), "reason": "capability"},
            )
        if self.server is not None:
            raise ToolError(
                f"GDB 服务已在端口 {self.port} 运行",
                code=GDB_ALREADY_RUNNING,
                details={"port": self.port},
            )
        active = [name for name, status in busy.items() if (status or {}).get("enabled")]
        if active:
            names = "和".join(BUSY_NAMES.get(name, name) for name in active)
            raise ToolError(
                f"{names}正在进行：先停止，再启动 GDB 服务",
                code=TARGET_IN_USE,
                details={name: busy.get(name) or {} for name in ("rtt", "watch")},
            )
        server = create(port, local_only, ctx)  # Raises GDB_PORT_IN_USE or GDB_UNSUPPORTED itself.
        self.server = server
        self.backend_id = backend_name(self.backend)
        self.port, self.address = int(server.port), str(server.address)
        self.started_at = timestamp()
        self._clients, self._sessions = [], 0
        self.state, self.reason, self.error = "listening", "user", ""
        self._due = self._clock() + SUPERVISE
        return self._publish()

    def stop(self, reason: str = "user", read_state: bool = False) -> dict:
        """End the service; the target is the tool's again. ``read_state`` adds ``target_state``.

        Reading the state can raise a transport error, which the worker handles as for any command.
        """
        server = self.server
        if server is None:
            return self.snapshot()
        try:
            if reason in CONNECTION_ENDS and hasattr(server, "abandon"):
                server.abandon()  # OpenOCD: the backend stops the whole process next.
            else:
                server.stop()
        except Exception as exc:
            if isinstance(exc, ToolError) and exc.code == GDB_STOP_TIMEOUT:
                self._stop_pending(exc)
            else:
                self._ended("stop_failed", str(exc), cleanup=False)
            raise
        else:
            self.server = None
            self._due = None
            self._clients = []
            self.state, self.reason, self.error = "stopped", reason, ""
            snapshot = self._publish()
        if read_state and self.backend.connected:
            state, _ = self.backend.sample([])
            snapshot["target_state"] = state
        return snapshot

    def _stop_pending(self, error: ToolError) -> None:
        self.state, self.reason, self.error = "error", "stop_timeout", str(error)
        self._due = self._clock() + SUPERVISE
        self._publish()

    def _ended(self, reason: str, error: str, *, cleanup: bool = True) -> None:
        """The server is gone by itself: the target is the tool's again."""
        server = self.server
        try:
            if cleanup and server is not None:
                server.stop()
        except ToolError as exc:
            if exc.code == GDB_STOP_TIMEOUT:
                self._stop_pending(exc)
                return
        except Exception:
            pass
        self.server = None
        self._due = None
        self._clients = []
        self.state, self.reason, self.error = "error", reason, error
        self._publish()

    # --- the worker's idle loop --------------------------------------------------------------------

    def wait_timeout(self) -> float | None:
        if self._due is None:
            return None
        return max(0.0, self._due - self._clock())

    def poll(self) -> None:
        if self._due is None or self._clock() < self._due:
            return
        self._due = self._clock() + SUPERVISE
        server = self.server
        if server is None:
            return
        if self.reason == "stop_timeout":
            if not server.alive():
                self.stop("user")
            return
        if not self.backend.connected:
            self._ended(
                "process_exit" if self.backend_id == "openocd" else "transport_error", "目标连接已断开"
            )
            return
        if not server.alive():
            self._ended("server_exit", server.error() or "GDB 服务意外结束")
            return
        clients, sessions = server.clients(), server.sessions()
        if clients == self._clients and sessions == self._sessions:
            return
        before = len(self._clients)
        self._clients, self._sessions = [dict(client) for client in clients], sessions
        # One leaving and another arriving between two looks counts as an arrival (sessions grew).
        self.reason = "client_detached" if len(clients) < before else "client_attached"
        self.state = "attached" if clients else "listening"
        self._publish()

    def shutdown(self) -> None:
        if self.server is not None:
            try:
                self.stop("worker_exit")
            except Exception:
                pass
