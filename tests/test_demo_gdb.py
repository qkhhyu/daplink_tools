"""The minimal GDB server of simulation mode (backends/demo_gdb.py, docs/debug-api.md#模拟)."""

from __future__ import annotations

import glob
import os
import re
import shutil
import socket
import struct
import subprocess
import time

import pytest

from daplink_tools.backends.demo import DemoBackend
from daplink_tools.backends.demo_gdb import (
    REGISTERS,
    TARGET_XML,
    DemoGdbTarget,
    MiniGdbServer,
    listen_socket,
    port_in_use,
)
from daplink_tools.core.models import ConnectionConfig


def wait_for(condition, timeout: float = 5.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if condition():
            return True
        time.sleep(0.02)
    return condition()


class Client:
    """A GDB remote protocol client, strict about framing, checksums and acknowledgements."""

    def __init__(self, port: int):
        self.sock = socket.create_connection(("127.0.0.1", port), timeout=5)
        self.buffer = b""
        self.ack = True

    def _fill(self) -> None:
        data = self.sock.recv(4096)
        if not data:
            raise EOFError("server closed the connection")
        self.buffer += data

    def byte(self) -> bytes:
        while not self.buffer:
            self._fill()
        first, self.buffer = self.buffer[:1], self.buffer[1:]
        return first

    def packet(self) -> bytes:
        while True:
            start = self.buffer.find(b"$")
            end = self.buffer.find(b"#", start + 1) if start >= 0 else -1
            if start >= 0 and end >= 0 and len(self.buffer) >= end + 3:
                assert start == 0, f"unexpected bytes before a packet: {self.buffer[:start]!r}"
                payload, checksum = self.buffer[1:end], self.buffer[end + 1 : end + 3]
                assert int(checksum, 16) == sum(payload) & 0xFF
                self.buffer = self.buffer[end + 3 :]
                if self.ack:
                    self.sock.sendall(b"+")
                return payload
            self._fill()

    def send(self, payload: bytes, checksum: int | None = None) -> None:
        value = sum(payload) & 0xFF if checksum is None else checksum
        self.sock.sendall(b"$" + payload + b"#%02x" % value)

    def command(self, payload: bytes) -> bytes:
        self.send(payload)
        if self.ack:
            assert self.byte() == b"+"
        return self.packet()

    def closed(self) -> bool:
        self.sock.settimeout(5)
        try:
            return self.sock.recv(1) == b""
        except ConnectionError:
            return True

    def close(self) -> None:
        self.sock.close()


@pytest.fixture
def backend():
    demo = DemoBackend()
    demo.connect(ConnectionConfig(probe_id="DEMO-CMSIS-DAP-001"))
    return demo


@pytest.fixture
def server(backend):
    lines: list[str] = []
    gdb = MiniGdbServer(DemoGdbTarget(backend), port=0, on_log=lines.append)
    gdb.log = lines
    gdb.start()
    yield gdb
    gdb.stop()


def test_packets_checksums_and_acknowledgements(server, backend):
    client = Client(server.port)
    try:
        features = client.command(b"qSupported:multiprocess+;swbreak+;xmlRegisters=i386")
        assert b"PacketSize=4000" in features and b"qXfer:features:read+" in features
        assert b"QStartNoAckMode+" in features
        first = client.command(b"qXfer:features:read:target.xml:0,40")
        rest = client.command(b"qXfer:features:read:target.xml:40,ffff")
        assert first[:1] == b"m" and rest[:1] == b"l"
        assert first[1:] + rest[1:] == TARGET_XML
        assert b"org.gnu.gdb.arm.m-profile" in TARGET_XML
        assert client.command(b"?") == b"S05"
        registers = client.command(b"g")
        assert len(registers) == len(REGISTERS) * 8
        values = list(struct.unpack(f"<{len(REGISTERS)}I", bytes.fromhex(registers.decode())))
        assert values == backend.read_core_registers(list(REGISTERS))
        assert client.command(b"pf") == struct.pack("<I", values[15]).hex().encode()
        assert client.command(b"m20000000,10") == backend.read(0x20000000, 16).hex().encode()
        assert client.command(b"M20001000,4:deadbeef") == b"OK"
        assert backend.read(0x20001000, 4) == bytes.fromhex("deadbeef")
        assert client.command(b"mffffff00,4") == b"E01"
        assert client.command(b"qTStatus") == b""
        assert client.command(b"vCont?") == b""
        assert client.command(b"qfThreadInfo") == b"m1"
        assert client.command(b"qsThreadInfo") == b"l"
        assert client.command(b"qAttached") == b"1"
        assert client.command(b"Hg0") == b"OK"
        client.send(b"?", checksum=0)  # A damaged packet is refused and never handled
        assert client.byte() == b"-"
        assert client.command(b"QStartNoAckMode") == b"OK"
        client.ack = False
        client.sock.sendall(b"+")  # GDB's last acknowledgement, ignored by the server
        assert client.command(b"?") == b"S05"  # No "+" in front of the reply any more
        assert client.command(b"D") == b"OK"
        assert client.closed()
    finally:
        client.close()


def test_halts_on_connect_and_resumes_after_the_last_client(server, backend):
    assert backend.state == "RUNNING"
    first = Client(server.port)
    assert wait_for(lambda: len(server.clients()) == 1)
    assert backend.state == "HALTED"
    second = Client(server.port)
    assert wait_for(lambda: len(server.clients()) == 2)
    assert server.sessions() == 2
    client = server.clients()[0]
    assert client["peer"].startswith("127.0.0.1:") and client["since"].endswith("+00:00")
    assert first.command(b"D") == b"OK"
    assert wait_for(lambda: len(server.clients()) == 1)
    assert backend.state == "HALTED"  # One client is still attached.
    second.close()
    assert wait_for(lambda: server.clients() == [])
    assert wait_for(lambda: backend.state == "RUNNING")
    assert server.sessions() == 2
    assert server.log.count(f"Info : accepting 'gdb' connection on tcp/{server.port}") == 2
    assert server.log.count("Info : dropped 'gdb' connection") == 2
    assert server.log[0] == f"Info : Listening on port {server.port} for gdb connections"
    first.close()


def test_continue_until_interrupted(server, backend):
    client = Client(server.port)
    try:
        assert wait_for(lambda: backend.state == "HALTED")
        client.send(b"c")
        assert client.byte() == b"+"
        assert wait_for(lambda: backend.state == "RUNNING")
        client.sock.sendall(b"\x03")
        assert client.packet() == b"S02"
        assert backend.state == "HALTED"
        client.send(b"c")
        assert client.byte() == b"+"
        assert wait_for(lambda: backend.state == "RUNNING")
        backend.halt()  # Something else halts the target: GDB is told it stopped.
        assert client.packet() == b"S05"
        assert client.command(b"s") == b"S05"
    finally:
        client.close()


def test_port_zero_port_in_use_and_address(backend):
    first = MiniGdbServer(DemoGdbTarget(backend), port=0)
    try:
        assert first.port > 0 and first.address == "127.0.0.1"
        assert not first.alive()  # Bound, not yet serving
        with pytest.raises(OSError) as error:
            MiniGdbServer(DemoGdbTarget(backend), port=first.port)
        assert port_in_use(error.value)
        first.start()
        assert first.alive() and first.error() == ""
    finally:
        first.stop()
    assert not first.alive()
    everywhere = MiniGdbServer(DemoGdbTarget(backend), port=0, local_only=False)
    try:
        assert everywhere.address == "0.0.0.0"
    finally:
        everywhere.stop()
    taken = listen_socket("127.0.0.1", 0)
    try:
        with pytest.raises(OSError) as error:
            MiniGdbServer(DemoGdbTarget(backend), port=taken.getsockname()[1])
        assert port_in_use(error.value)
    finally:
        taken.close()


def test_stop_drops_clients_and_can_repeat(server, backend):
    clients = [Client(server.port), Client(server.port)]
    try:
        assert wait_for(lambda: len(server.clients()) == 2)
        server.stop()
        assert all(client.closed() for client in clients)
        assert server.clients() == [] and not server.alive()
        assert server.sessions() == 2
        assert wait_for(lambda: backend.state == "RUNNING")
        server.stop()
        with pytest.raises(OSError):
            socket.create_connection(("127.0.0.1", server.port), timeout=1).close()
    finally:
        for client in clients:
            client.close()


def _arm_gdb() -> str | None:
    """arm-none-eabi-gdb from DAPLINK_TEST_ARM_GDB, PATH or the Arm GNU Toolchain install folders."""
    explicit = os.environ.get("DAPLINK_TEST_ARM_GDB", "").strip()
    if explicit:
        return explicit if os.path.isfile(explicit) else None
    found = shutil.which("arm-none-eabi-gdb")
    if found:
        return found
    roots = {os.environ.get(name) for name in ("ProgramFiles", "ProgramFiles(x86)", "ProgramW6432")}
    for root in sorted(root for root in roots if root):
        pattern = os.path.join(root, "Arm GNU Toolchain arm-none-eabi", "*", "bin", "arm-none-eabi-gdb.exe")
        installed = sorted(glob.glob(pattern), reverse=True)  # The newest release first
        if installed:
            return installed[0]
    return None


@pytest.mark.skipif(_arm_gdb() is None, reason="arm-none-eabi-gdb is not installed")
def test_arm_gdb_reads_registers_and_memory(server, backend):
    expected = backend.read(0x20000000, 16)
    words = struct.unpack("<4I", expected)
    backend.halt()
    pc = backend.read_core_registers(["pc"])[0]
    backend.control("resume", "default")
    done = subprocess.run(
        [
            _arm_gdb(),
            "--batch",
            "-nx",
            "-ex",
            "set pagination off",
            "-ex",
            f"target extended-remote 127.0.0.1:{server.port}",
            "-ex",
            "info registers",
            "-ex",
            "x/4wx 0x20000000",
            "-ex",
            "detach",
        ],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        timeout=60,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    output = done.stdout.decode("utf-8", "replace") + done.stderr.decode("utf-8", "replace")
    assert done.returncode == 0, output
    assert "xpsr" in output and "sp " in output
    assert f"0x{pc:x}" in output
    assert re.search(r"0x20000000:\s+" + r"\s+".join(f"0x{word:08x}" for word in words), output), output
    assert wait_for(lambda: server.clients() == [])
    assert server.sessions() == 1
    assert wait_for(lambda: backend.state == "RUNNING")
