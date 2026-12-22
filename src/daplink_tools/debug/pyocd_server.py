"""pyOCD's own GDB server on the worker's open session, seen as a debug.gdb.GdbServer.

No second session or program opens the probe. pyOCD halts the target when a client connects and resumes
it after the last one detaches; this adapter does not change that. ``persist`` keeps the port open after a
client leaves, as debugging means reconnecting often.
"""

from __future__ import annotations

from .gdb import listen_address, timestamp

STOP_WAIT = 5.0  # Seconds to wait for the server thread, which closes its clients on the way out.


class PyOcdGdbServer:
    def __init__(self, session, port: int, local_only: bool):
        from pyocd.gdbserver import GDBServer

        session.options.update(
            {
                "gdbserver_port": port,
                "persist": True,
                "serve_local_only": local_only,
                "enable_semihosting": False,
            }
        )
        self._server = GDBServer(session)
        self.port = int(self._server.port)  # Read back: port 0 lets the listener choose.
        self.address = listen_address(local_only)
        self._since: dict[int, str] = {}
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
        return self._server.is_alive() and not self._server.shutdown_event.is_set()

    def error(self) -> str:
        return "" if self.alive() else "pyOCD 的 GDB 服务线程已结束"

    def stop(self) -> None:
        server = self._server
        server.shutdown_event.set()
        if server.is_alive():
            server.join(STOP_WAIT)
        # The server subscribes to the session for good; a later server would add its own.
        for notifier, callback in (
            (server.session, server.event_handler),
            (server.session.options, server._option_did_change),
        ):
            try:
                notifier.unsubscribe(callback)
            except Exception:
                pass
