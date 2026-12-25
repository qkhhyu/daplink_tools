"""GDB service and target ownership (docs/debug-api.md#测试与验收), on the demo backend."""

from __future__ import annotations

import socket
import sys
import time

import pytest
from test_rtt_worker import Worker

from daplink_tools.backends.demo import DemoBackend
from daplink_tools.backends.demo_gdb import listen_socket
from daplink_tools.core import ownership
from daplink_tools.core.models import ConnectionConfig, OperationContext, ToolError
from daplink_tools.core.service import OperationService
from daplink_tools.debug.gdb import gdb_params

REFUSED = (
    "info",
    "read",
    "read_ranges",
    "prepare",
    "execute",
    "verify",
    "control",
    "core_snapshot",
    "read_mmio",
    "rtt_start",
    "rtt_resume",
    "rtt_pause",
    "rtt_send",
    "watch_start",
    "watch_resume",
    "flow_run",
    "connect",
)
ALLOWED = (
    "gdb_start",
    "gdb_status",
    "gdb_stop",
    "disconnect",
    "discover",
    "inspect",
    "discard",
    "rtt_status",
    "rtt_stop",
    "rtt_record",
    "watch_status",
    "watch_stop",
    "openocd_command",
    "serial_open",
)


def test_the_gdb_client_owns_the_target_while_the_service_runs():
    for command in REFUSED + ALLOWED:
        assert ownership.allowed(ownership.TOOL, command)
    for command in ALLOWED:
        assert ownership.allowed(ownership.GDB, command), command
    for command in REFUSED:
        with pytest.raises(ToolError) as caught:
            ownership.check(ownership.GDB, command)
        assert caught.value.code == "TARGET_OWNED_BY_GDB" and caught.value.details == {"command": command}


@pytest.mark.parametrize(
    "params",
    [{"port": 80}, {"port": 70000}, {"port": True}, {"port": "3333"}, {"local_only": 1}, {"host": "x"}],
)
def test_gdb_start_parameters_are_checked(params):
    with pytest.raises(ToolError):
        gdb_params(params)


def test_gdb_start_defaults():
    assert gdb_params({}) == (3333, True)
    assert gdb_params({"port": 0, "local_only": False}) == (0, False)


# --- the service on the demo target --------------------------------------------------------------------


class Session:
    def __init__(self):
        self.events: list[dict] = []
        self.backend = DemoBackend()
        self.service = OperationService(self.backend, self.events.append)

    def __call__(self, command: str, params: dict | None = None) -> dict:
        return self.service.dispatch(command, params or {}, OperationContext())

    def connect(self) -> None:
        self("connect", {"probe_id": "DEMO-CMSIS-DAP-001"})

    def until(self, predicate, timeout: float = 5.0) -> None:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            self.service.poll()
            if predicate():
                return
            time.sleep(0.02)
        raise TimeoutError(self.service.gdb.snapshot())

    def states(self) -> list[tuple[str, str]]:
        return [(e["state"], e["reason"]) for e in self.events if e.get("event") == "gdb_state"]


@pytest.fixture
def session():
    session = Session()
    yield session
    session.service.shutdown()
    session.backend.disconnect()


def packet(text: str) -> bytes:
    return f"${text}#{sum(text.encode()) % 256:02x}".encode()


def exchange(client: socket.socket, text: str) -> str:
    """Send one packet and return the reply's payload (acks skipped)."""
    client.sendall(packet(text))
    data = b""
    while True:
        data += client.recv(4096)
        start = data.find(b"$")
        end = data.find(b"#", start + 1) if start >= 0 else -1
        if end >= 0 and len(data) >= end + 3:
            client.sendall(b"+")
            return data[start + 1 : end].decode()


def builtin_nrf54l15_server(monkeypatch, tmp_path, selected=0, port=0):
    """pyOCD's own GDBServer on its built-in nRF54L15 target; only the CPU cores and USB are stand-ins."""
    from unittest.mock import Mock

    from pyocd.core.session import Session
    from pyocd.coresight.cortex_m import CortexM
    from pyocd.tools.lists import StubProbe

    from daplink_tools.debug.pyocd_server import PyOcdGdbServer

    monkeypatch.chdir(tmp_path)  # Constructing a session changes to its project folder.
    options = {"target_override": "nrf54l", "no_config": True, "project_dir": str(tmp_path)}
    session = Session(StubProbe(), auto_open=False, options=options)
    monkeypatch.setattr(Session, "is_open", property(lambda self: True))
    target = session.target
    assert type(target).__name__ == "NRF54L15" and not hasattr(target, "ap")
    cores = {number: Mock(spec=CortexM, ap=Mock(address=number)) for number in (0, 1)}
    for core in cores.values():
        # A client session lists the core's registers for GDB.
        core.get_target_context.return_value.core.core_registers.iter_matching.return_value = []
        core.get_vector_catch.return_value = 0  # What the target had: no vector catch.
    target.cores.update(cores)
    target.selected_core = selected
    return PyOcdGdbServer(session, port, True), cores


@pytest.mark.parametrize("selected", [0, 1])
def test_pyocd_gdb_serves_the_selected_core_of_the_builtin_nrf54l15(monkeypatch, tmp_path, selected):
    """Given no core, GDBServer served the whole SoC: "'NRF54L15' object has no attribute 'ap'"."""
    from unittest.mock import call

    from pyocd.core.target import Target
    from pyocd.utility.stdio import StdioHandler

    with socket.socket() as free:
        free.bind(("127.0.0.1", 0))
        port = free.getsockname()[1]
    server, cores = builtin_nrf54l15_server(monkeypatch, tmp_path, selected, port)
    session = server._server.session
    try:
        # pyOCD adds the core number to a single port; the requested one is kept.
        assert server.port == port and server.alive()
        assert server._server.core == selected and server._server.target is cores[selected]
        assert session.options.get("stdio_mode") == "off"
        assert StdioHandler(session).info == "off"
    finally:
        server.stop()
    assert not server.alive()
    # pyOCD catches HardFault for the debugger; afterwards the target has its own setting again.
    assert cores[selected].set_vector_catch.call_args_list == [call(Target.VectorCatch.HARD_FAULT), call(0)]


def test_pyocd_gdb_stop_ends_attached_clients_before_the_tool_has_the_target(monkeypatch, tmp_path):
    """A client thread waiting for its next packet stayed until one came, then resumed the target."""
    from pyocd.core.target import Target

    server, cores = builtin_nrf54l15_server(monkeypatch, tmp_path)
    cores[0].get_state.return_value = Target.State.HALTED
    with socket.create_connection(("127.0.0.1", server.port), timeout=5) as client:
        deadline = time.monotonic() + 5
        while not server.clients() and time.monotonic() < deadline:
            time.sleep(0.02)
        threads = list(server._server.client_sessions)
        assert len(threads) == 1
        server.stop()
        assert not server.alive() and not threads[0].is_alive()
        cores[0].resume.assert_called_once()  # pyOCD's own resume as its last client leaves.
        try:
            assert client.recv(16) == b""  # GDB is told at once.
        except (ConnectionResetError, ConnectionAbortedError):
            pass


def test_pyocd_gdb_stop_also_ends_a_client_connecting_meanwhile(monkeypatch, tmp_path):
    server, cores = builtin_nrf54l15_server(monkeypatch, tmp_path)
    # pyOCD lists a new client, halts the core and only then starts the client's thread.
    cores[0].halt.side_effect = lambda: server._server.shutdown_event.wait(5)
    with socket.create_connection(("127.0.0.1", server.port), timeout=5):
        deadline = time.monotonic() + 5
        while not server._server.client_sessions and time.monotonic() < deadline:
            time.sleep(0.02)
        threads = list(server._server.client_sessions)
        assert len(threads) == 1 and threads[0].ident is None
        server.stop()
        assert threads[0].ident is not None  # Started after the stop began, and ended by it.
        assert not server.alive() and not threads[0].is_alive()


def test_pyocd_gdb_monitor_commands_run_on_the_served_core(monkeypatch, tmp_path):
    """Cortex-Debug's attach sends `monitor halt` first; pyOCD's command context must have the served core."""
    from pyocd.core.target import Target

    server, cores = builtin_nrf54l15_server(monkeypatch, tmp_path, selected=1)
    cores[1].get_state.return_value = Target.State.HALTED  # What `halt` reports back.
    try:
        with socket.create_connection(("127.0.0.1", server.port), timeout=5) as client:
            deadline = time.monotonic() + 5
            while not server.clients() and time.monotonic() < deadline:
                time.sleep(0.02)
            cores[1].halt.reset_mock()  # pyOCD halts the core before it starts a client's thread.
            reply = exchange(client, "qRcmd," + b"halt".hex())
            assert bytes.fromhex(reply).decode() == "Successfully halted device\n"
            cores[1].halt.assert_called_once()
            cores[0].halt.assert_not_called()
    finally:
        server.stop()


def test_pyocd_stop_timeout_keeps_target_owned_until_thread_exits(session, monkeypatch):
    import threading
    from types import SimpleNamespace
    from unittest.mock import Mock

    from daplink_tools.debug import pyocd_server
    from daplink_tools.debug.pyocd_server import PyOcdGdbServer

    monkeypatch.setattr(pyocd_server, "STOP_WAIT", 0.2)
    session.connect()
    thread = SimpleNamespace(
        shutdown_event=SimpleNamespace(set=lambda: None, is_set=lambda: True),
        is_alive=lambda: True,
        client_sessions_lock=threading.Lock(),
        client_sessions=[],
        session=SimpleNamespace(options=None),
        event_handler=None,
        _option_did_change=None,
    )
    adapter = object.__new__(PyOcdGdbServer)
    adapter._server, adapter._leaving = thread, []
    adapter._core, adapter._vector_catch = Mock(), 0
    session.service.gdb.server = adapter
    with pytest.raises(ToolError) as caught:
        session("gdb_stop")
    assert caught.value.code == "GDB_STOP_TIMEOUT"
    assert session("gdb_status")["owner"] == "gdb"
    with pytest.raises(ToolError) as blocked:
        session("control", {"action": "reset"})
    assert blocked.value.code == "TARGET_OWNED_BY_GDB"
    adapter._core.set_vector_catch.assert_not_called()  # Not while the thread can still use the target.
    thread.is_alive = lambda: False
    session.until(lambda: not session.service.gdb.running)
    assert session("gdb_status")["owner"] == "tool"
    adapter._core.set_vector_catch.assert_called_once_with(0)


def test_gdb_handoff_invalidates_old_write_plans(session):
    session.connect()
    plan = session("prepare", {"kind": "write", "address": 0, "data": "AA"})
    session("gdb_start", {"port": 0})
    session("gdb_stop")
    with pytest.raises(ToolError, match="失效"):
        session("execute", {"token": plan["token"]})


def test_a_client_attaches_and_detaches_and_the_tool_gets_the_target_back(session):
    with pytest.raises(ToolError, match="请先连接"):
        session("gdb_start", {"port": 0})
    session.connect()
    assert "gdb" in session("info")["capabilities"]
    started = session("gdb_start", {"port": 0})
    port = started["port"]
    assert started["state"] == "listening" and started["owner"] == "gdb" and port > 0
    assert started["address"] == "127.0.0.1" and started["backend"] == "pyocd" and started["clients"] == []
    assert started["started_at"].endswith("+00:00")
    with pytest.raises(ToolError) as caught:
        session("read", {"address": "0x20000000", "length": "4"})
    assert caught.value.code == "TARGET_OWNED_BY_GDB"
    with pytest.raises(ToolError) as caught:
        session("gdb_start", {"port": 0})
    assert caught.value.code == "GDB_ALREADY_RUNNING" and caught.value.details == {"port": port}

    client = socket.create_connection(("127.0.0.1", port), timeout=5)
    session.until(lambda: session.service.gdb.state == "attached")
    snapshot = session("gdb_status")
    assert snapshot["reason"] == "client_attached" and snapshot["sessions"] == 1
    (attached,) = snapshot["clients"]
    assert attached["peer"] == f"127.0.0.1:{client.getsockname()[1]}"
    assert session.backend.state == "HALTED"  # Halted on attach, as pyOCD does.
    assert exchange(client, "?").startswith(("S", "T"))
    registers = exchange(client, "g")
    assert len(registers) == 17 * 8
    assert exchange(client, "D") == "OK"
    client.close()
    session.until(lambda: session.service.gdb.state == "listening")
    assert session.service.gdb.reason == "client_detached"
    assert session.backend.state == "RUNNING"  # Resumed after the last client left.

    stopped = session("gdb_stop")
    assert (
        stopped["state"] == "stopped" and stopped["owner"] == "tool" and stopped["target_state"] == "RUNNING"
    )
    assert session("gdb_stop")["state"] == "stopped"  # Again: nothing to do.
    assert session.states() == [
        ("listening", "user"),
        ("attached", "client_attached"),
        ("listening", "client_detached"),
        ("stopped", "user"),
    ]
    session("read", {"address": "0x20000000", "length": "4"})  # The tool's again.
    restarted = session("gdb_start", {"port": port})  # The same port right after a client used it.
    assert restarted["port"] == port
    session("gdb_stop")


def test_a_taken_port_is_refused(session):
    session.connect()
    taken = listen_socket("127.0.0.1", 0)
    try:
        port = taken.getsockname()[1]
        with pytest.raises(ToolError) as caught:
            session("gdb_start", {"port": port})
        assert caught.value.code == "GDB_PORT_IN_USE" and caught.value.details == {"port": port}
        assert session.service.gdb.owner == "tool"
    finally:
        taken.close()


def test_the_service_waits_for_rtt_and_the_watch_to_stop(session, tmp_path):
    session.connect()
    session("rtt_start", {"address": "0x20010000", "record_dir": str(tmp_path)})
    with pytest.raises(ToolError) as caught:
        session("gdb_start", {"port": 0})
    assert caught.value.code == "TARGET_IN_USE"
    assert caught.value.details["rtt"]["enabled"] and not caught.value.details["watch"]["enabled"]
    session("rtt_stop")
    assert session("gdb_start", {"port": 0})["state"] == "listening"
    with pytest.raises(ToolError) as caught:
        session("rtt_start", {"address": "0x20010000"})
    assert caught.value.code == "TARGET_OWNED_BY_GDB"
    assert session("rtt_status")["enabled"] is False


def test_disconnecting_ends_the_service_and_closes_its_clients(session):
    session.connect()
    port = session("gdb_start", {"port": 0})["port"]
    client = socket.create_connection(("127.0.0.1", port), timeout=5)
    session.until(lambda: session.service.gdb.state == "attached")
    assert session("disconnect") == {"connected": False}
    assert session.service.gdb.owner == "tool" and session.states()[-1] == ("stopped", "disconnect")
    client.settimeout(2)
    assert client.recv(16) == b""  # The server closed the connection.
    client.close()
    with pytest.raises(OSError):
        socket.create_connection(("127.0.0.1", port), timeout=1).close()


def test_a_server_that_ends_by_itself_gives_the_target_back(session):
    session.connect()
    session("gdb_start", {"port": 0})
    server = session.service.gdb.server
    server._stopping.set()  # As if its thread had ended.
    session.until(lambda: session.service.gdb.owner == "tool")
    assert session.service.gdb.state == "error" and session.service.gdb.reason == "server_exit"
    session("info")


# --- through the worker process ------------------------------------------------------------------------


@pytest.mark.skipif(sys.platform != "win32" and not hasattr(socket, "SO_REUSEADDR"), reason="sockets")
def test_the_worker_reports_clients_and_ends_the_service_when_it_exits():
    worker = Worker()
    try:
        worker.request("connect", {"probe_id": "DEMO-CMSIS-DAP-001"})
        port = worker.request("gdb_start", {"port": 0})["port"]
        refused = worker.request("control", {"action": "halt"}, error=True)
        assert refused["code"] == "TARGET_OWNED_BY_GDB" and refused["connected"] is True
        client = socket.create_connection(("127.0.0.1", port), timeout=5)
        event = worker.wait(lambda e: e["event"] == "gdb_state" and e["state"] == "attached")
        assert event["clients"][0]["peer"].startswith("127.0.0.1:") and "id" not in event
        client.close()
        worker.wait(lambda e: e["event"] == "gdb_state" and e["reason"] == "client_detached")
        assert worker.request("gdb_status")["owner"] == "gdb"
    finally:
        worker.close()
    with pytest.raises(OSError):
        socket.create_connection(("127.0.0.1", port), timeout=1).close()


def test_a_backend_without_a_gdb_server_says_so():
    backend = DemoBackend()
    backend.connect(ConnectionConfig(probe_id="DEMO-CMSIS-DAP-001"))
    service = OperationService(backend)
    service.gdb.backend = object.__new__(type("Plain", (), {"connected": True}))
    with pytest.raises(ToolError) as caught:
        service.gdb.start({}, OperationContext(), {})
    assert caught.value.code == "GDB_UNSUPPORTED" and caught.value.details["reason"] == "capability"
