"""pyOCD's own GDB server on the worker's open session, seen as a debug.gdb.GdbServer.

No second session or program opens the probe. pyOCD halts the target when a client connects and resumes
it after the last one detaches; this adapter does not change that. ``persist`` keeps the port open after a
client leaves, as debugging means reconnecting often.
"""

from __future__ import annotations

import time

from daplink_tools.core.models import ToolError

from .gdb import GDB_STOP_TIMEOUT, GDB_UNSUPPORTED, listen_address, timestamp

STOP_WAIT = 5.0  # Seconds to wait for the server and client threads to end.
STOP_POLL = 0.05


def close_client(client) -> None:
    """Mark a pyOCD GDB client's connection closed: its thread then closes the socket and ends.

    pyOCD 0.45 waits in receive() until a packet comes or the connection is marked closed, and
    stopping its packet thread does not mark it. A client still starting has no packet thread
    yet; the next look finds it.
    """
    packets = client._packet_io
    if packets is not None:
        packets._closed = True


def selected_core(target) -> int:
    """The number of the core the tool works on: pyOCD's selected core (``primary_core``).

    GDBServer needs it. Without one it serves the whole SoC, whose command context then asks the
    SoC for the core's AP and fails (pyOCD's own gdbserver command always passes a core).
    """
    selected = target.selected_core
    for number, core in target.cores.items():
        if core is selected:
            return number
    raise ToolError("目标没有可调试的 CPU 核，无法启动 GDB 服务", code=GDB_UNSUPPORTED)


class PyOcdGdbServer:
    def __init__(self, session, port: int, local_only: bool):
        from pyocd.gdbserver import GDBServer

        core = selected_core(session.target)
        session.options.update(
            {
                # A single port gets the core number added; a tuple is indexed by it instead.
                "gdbserver_port": (port,) * (core + 1),
                "persist": True,
                "serve_local_only": local_only,
                "enable_semihosting": False,
                # GDBServer constructs a stdio handler even with semihosting disabled.
                "stdio_mode": "off",
            }
        )
        # The server turns on its vector catch (HardFault by default, for the debugger). Left on, it
        # outlives the session and halts the core on a later fault instead of running the firmware's
        # own handler. stop() puts back what the target had.
        self._core = session.target.cores[core]
        self._vector_catch = self._core.get_vector_catch()
        self._server = GDBServer(session, core=core)
        self.port = int(self._server.port)  # Read back: port 0 lets the listener choose.
        self.address = listen_address(local_only)
        self._since: dict[int, str] = {}
        self._leaving: list = []  # Client threads of a stopping server; see stop().
        self._server.start()

    def clients(self) -> list[dict]:
        server = self._server
        with server.client_sessions_lock:
            sessions = [client for client in server.client_sessions if client.is_socket_connected]
        result = []
        for client in sessions:
            since = self._since.setdefault(client.index, timestamp())
            try:
                peer = client._connected_socket.get_remote_address()
            except Exception:
                peer = None
            if isinstance(peer, str) and peer.startswith("localhost:"):
                peer = "127.0.0.1:" + peer.split(":", 1)[1]
            result.append({"peer": peer, "since": since})
        return result

    def sessions(self) -> int:
        return int(self._server.client_last_index)

    def alive(self) -> bool:
        # shutdown_event requests a stop. The threads can still be using the session.
        return any(thread.is_alive() for thread in (self._server, *self._leaving))

    def error(self) -> str:
        return "" if self.alive() else "pyOCD 的 GDB 服务线程已结束"

    def stop(self) -> None:
        """End the server and its client threads before the tool uses the target again.

        The server waits only a second for each client thread, which can still be busy (a GDB
        ``load``). A client thread waiting for its next packet sees the stop only when one arrives,
        and on leaving resumes the target if it is halted. Closing the connections ends those now,
        including one that connects while the server stops.
        """
        server = self._server
        server.shutdown_event.set()
        deadline = time.monotonic() + STOP_WAIT
        while True:
            with server.client_sessions_lock:
                self._leaving += [client for client in server.client_sessions if client not in self._leaving]
            for client in self._leaving:
                close_client(client)
            if not self.alive() or time.monotonic() >= deadline:
                break
            time.sleep(STOP_POLL)
        if self.alive():
            raise ToolError(
                "pyOCD 调试线程仍在退出，暂不能操作目标。线程退出后将自动释放目标。",
                code=GDB_STOP_TIMEOUT,
            )
        try:
            self._core.set_vector_catch(self._vector_catch)
        except Exception:
            pass  # The probe may be gone; the next access to the target reports that.
        # The server subscribes to the session for good; a later server would add its own.
        for notifier, callback in (
            (server.session, server.event_handler),
            (server.session.options, server._option_did_change),
        ):
            try:
                notifier.unsubscribe(callback)
            except Exception:
                pass
