"""A minimal GDB remote serial protocol server (docs/debug-api.md#模拟).

It serves what a GDB client needs to attach to a halted Cortex-M: the register description, the core
registers, memory reads and writes, stopping, continuing and detaching. It never single-steps or stops at a
breakpoint; it exists so the debug service, its ownership rules and client tracking can be exercised
without hardware, in demo mode and inside the simulated OpenOCD. No Qt imports.

Like pyOCD's GDB server it halts the target when a client connects and resumes a halted target when the
last client leaves.
"""

from __future__ import annotations

import errno
import socket
import struct
import sys
import threading
from datetime import datetime, timezone
from typing import Callable, Protocol

# Core registers in GDB's numbering, which target.xml declares as 0..16; ``g`` sends them in this order.
REGISTERS = tuple(f"r{index}" for index in range(13)) + ("sp", "lr", "pc", "xpsr")
_TYPES = {"sp": "data_ptr", "pc": "code_ptr"}
TARGET_XML = (
    '<?xml version="1.0"?>\n<!DOCTYPE target SYSTEM "gdb-target.dtd">\n<target version="1.0">\n'
    "<architecture>arm</architecture>\n"
    '<feature name="org.gnu.gdb.arm.m-profile">\n'
    + "".join(
        f'<reg name="{name}" bitsize="32" regnum="{index}" type="{_TYPES.get(name, "uint32")}"'
        ' group="general"/>\n'
        for index, name in enumerate(REGISTERS)
    )
    + "</feature>\n</target>\n"
).encode()
PACKET_SIZE = 0x4000  # The largest packet the client may send; memory replies stay within it too.
POLL = 0.05  # Seconds between checks for stop requests and for a target halting by itself.
SIGINT, SIGTRAP = 2, 5


def utc_timestamp() -> str:
    """Now as UTC ISO 8601 with milliseconds, the time format of the debug events.

    The offset is written ``+00:00`` (not ``Z``) so Python 3.10's ``fromisoformat`` reads it back.
    """
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def port_in_use(error: BaseException) -> bool:
    """Whether binding failed because the port is taken (or reserved, as Windows reports it)."""
    codes = {
        errno.EADDRINUSE,
        errno.EACCES,
        getattr(errno, "WSAEADDRINUSE", -1),
        getattr(errno, "WSAEACCES", -1),
    }
    return isinstance(error, OSError) and error.errno in codes


def listen_socket(address: str, port: int, backlog: int = 4) -> socket.socket:
    """A listening TCP socket that refuses a port another program already uses.

    On Windows SO_REUSEADDR would let two programs share a port, so the port is bound exclusively; elsewhere
    SO_REUSEADDR only allows quick reuse after a restart.
    """
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        if sys.platform == "win32":
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        else:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind((address, port))
        sock.listen(backlog)
    except BaseException:
        sock.close()
        raise
    return sock


class GdbTarget(Protocol):
    def read_memory(self, address: int, length: int) -> bytes: ...
    def write_memory(self, address: int, data: bytes) -> None: ...
    def read_registers(self) -> list[int]: ...  # r0..r12, sp, lr, pc, xpsr (17 values)
    def halt(self) -> None: ...
    def resume(self) -> None: ...
    def is_halted(self) -> bool: ...


class DemoGdbTarget:
    """GdbTarget over a backend (the simulated one): memory and registers exactly as the backend has them."""

    def __init__(self, backend):
        self.backend = backend

    def read_memory(self, address: int, length: int) -> bytes:
        return bytes(self.backend.read(address, length))

    def write_memory(self, address: int, data: bytes) -> None:
        self.backend.write_ram(address, bytes(data))

    def read_registers(self) -> list[int]:
        return [int(value) for value in self.backend.read_core_registers(list(REGISTERS))]

    def halt(self) -> None:
        self.backend.halt()

    def resume(self) -> None:
        self.backend.control("resume", "default")

    def is_halted(self) -> bool:
        state = getattr(self.backend, "state", None)
        if not isinstance(state, str):
            state = str(self.backend.info().get("state", ""))
        return state.upper() == "HALTED"


class MiniGdbServer:
    """GDB remote protocol on one TCP port, over a GdbTarget.

    The port is bound in the constructor, so a taken port raises OSError there (``port_in_use`` tells
    that case apart); port 0 picks a free one, read back from ``port``. Every target access holds
    ``lock``, which the owner of the target can share. ``on_log`` receives lines in OpenOCD's format.
    """

    def __init__(
        self,
        target: GdbTarget,
        port: int = 3333,
        local_only: bool = True,
        on_log: Callable[[str], None] | None = None,
        lock: threading.RLock | None = None,
    ):
        self.target = target
        self.address = "127.0.0.1" if local_only else "0.0.0.0"
        self.lock = lock if lock is not None else threading.RLock()
        self._on_log = on_log
        self._listener = listen_socket(self.address, port)
        self._listener.settimeout(POLL * 4)
        self.port: int = self._listener.getsockname()[1]
        self._guard = threading.Lock()  # clients, sessions and threads
        self._clients: dict[socket.socket, dict] = {}
        self._threads: list[threading.Thread] = []
        self._sessions = 0
        self._error = ""
        self._stopping = threading.Event()
        self._accept_thread: threading.Thread | None = None

    # --- state ---------------------------------------------------------------------------------------

    def start(self) -> None:
        if self._accept_thread is not None or self._stopping.is_set():
            return
        self._log(f"Info : Listening on port {self.port} for gdb connections")
        self._accept_thread = threading.Thread(
            target=self._accept_loop, name=f"gdb-server-{self.port}", daemon=True
        )
        self._accept_thread.start()

    def clients(self) -> list[dict]:
        with self._guard:
            return [dict(record) for record in self._clients.values()]

    def sessions(self) -> int:
        with self._guard:
            return self._sessions

    def alive(self) -> bool:
        thread = self._accept_thread
        return thread is not None and thread.is_alive() and not self._stopping.is_set()

    def error(self) -> str:
        return self._error

    def stop(self) -> None:
        """Close the port and every client, then wait for the threads. Safe to call again."""
        self._stopping.set()
        try:
            self._listener.close()
        except OSError:
            pass
        with self._guard:
            connections = list(self._clients)
            threads = [self._accept_thread, *self._threads]
        for connection in connections:
            try:
                connection.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
        for thread in threads:
            if thread is not None and thread is not threading.current_thread():
                thread.join(2.0)

    # --- connections ---------------------------------------------------------------------------------

    def _log(self, line: str) -> None:
        if self._on_log is not None:
            try:
                self._on_log(line)
            except Exception:
                pass

    def _accept_loop(self) -> None:
        try:
            while not self._stopping.is_set():
                try:
                    connection, peer = self._listener.accept()
                except socket.timeout:
                    continue
                except OSError:
                    if self._stopping.is_set():
                        break
                    raise
                self._attach(connection, peer)
        except Exception as exc:
            self._error = f"GDB 服务异常结束：{exc}"
            self._log(f"Error: gdb server stopped: {exc}")

    def _attach(self, connection: socket.socket, peer) -> None:
        connection.settimeout(POLL)
        try:
            connection.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        except OSError:
            pass
        try:
            with self.lock:
                if not self.target.is_halted():
                    self.target.halt()
        except Exception as exc:
            self._log(f"Error: halt on gdb attach failed: {exc}")
        with self._guard:
            self._clients[connection] = {"peer": f"{peer[0]}:{peer[1]}", "since": utc_timestamp()}
            self._sessions += 1
            thread = threading.Thread(
                target=self._serve, args=(connection,), name=f"gdb-client-{peer[1]}", daemon=True
            )
            self._threads = [item for item in self._threads if item.is_alive()] + [thread]
        self._log(f"Info : accepting 'gdb' connection on tcp/{self.port}")
        thread.start()

    def _serve(self, connection: socket.socket) -> None:
        try:
            _Session(self, connection).run()
        except Exception:
            pass  # A client that vanished; the connection is dropped below either way.
        finally:
            self._detach(connection)

    def _detach(self, connection: socket.socket) -> None:
        with self._guard:
            known = self._clients.pop(connection, None) is not None
            remaining = len(self._clients)
        try:
            connection.close()
        except OSError:
            pass
        if not known:
            return
        self._log("Info : dropped 'gdb' connection")
        if remaining == 0:
            try:
                with self.lock:
                    if self.target.is_halted():
                        self.target.resume()
            except Exception as exc:
                self._log(f"Error: resume after gdb detach failed: {exc}")


class _Session:
    """One client connection: packet framing, acknowledgements and the packets this server knows."""

    def __init__(self, server: MiniGdbServer, connection: socket.socket):
        self.server, self.connection = server, connection
        self.ack = True
        self.buffer = bytearray()
        self.last = b""
        self.running = False
        self.closing = False

    def run(self) -> None:
        while not self.closing and not self.server._stopping.is_set():
            if self.running:
                self._check_halted()
            try:
                data = self.connection.recv(4096)
            except socket.timeout:
                continue
            if not data:
                return
            self.buffer += data
            self._process()

    # --- framing -------------------------------------------------------------------------------------

    def _process(self) -> None:
        while self.buffer and not self.closing:
            first = self.buffer[0]
            if first == 0x03:  # Ctrl-C: stop the running target
                del self.buffer[0]
                self._interrupt()
                continue
            if first in b"+-":
                del self.buffer[0]
                if first == ord("-") and self.ack and self.last:
                    self._write(self.last)
                continue
            if first != ord("$"):
                del self.buffer[0]
                continue
            end = self.buffer.find(b"#")
            if end < 0 or len(self.buffer) < end + 3:
                return  # The rest of the packet has not arrived yet.
            body, checksum = bytes(self.buffer[1:end]), bytes(self.buffer[end + 1 : end + 3])
            del self.buffer[: end + 3]
            if self.ack:
                try:
                    valid = int(checksum, 16) == sum(body) & 0xFF
                except ValueError:
                    valid = False
                self._write(b"+" if valid else b"-")
                if not valid:
                    continue
            reply = self._handle(body)
            if reply is not None:
                self._send(reply)
            if body == b"QStartNoAckMode":
                self.ack = False

    def _write(self, data: bytes) -> None:
        self.connection.sendall(data)

    def _send(self, payload: bytes) -> None:
        packet = b"$" + payload + b"#" + b"%02x" % (sum(payload) & 0xFF)
        self.last = packet
        self._write(packet)

    # --- packets -------------------------------------------------------------------------------------

    def _handle(self, packet: bytes) -> bytes | None:
        text = packet.decode("latin-1")
        kind = text[:1]
        if text == "?":
            return self._stop_reply()
        if kind == "g":
            return self._read_registers()
        if kind == "G":
            return b"E01"  # Registers are read-only here.
        if kind == "p":
            return self._read_register(text[1:])
        if kind == "m":
            return self._read_memory(text[1:])
        if kind == "M":
            return self._write_memory(text[1:])
        if kind == "c":
            return self._continue()
        if kind == "s":
            return self._step()
        if kind == "D":
            self.closing = True
            return b"OK"
        if kind == "k":
            self.closing = True
            return None
        if kind in "HT!":
            return b"OK"
        if kind in "Zz" and text[1:2] in ("0", "1"):
            return b"OK"  # Breakpoints are accepted and never hit; GDB then leaves memory unchanged.
        if text.startswith("qSupported"):
            return b"PacketSize=%x;qXfer:features:read+;QStartNoAckMode+" % PACKET_SIZE
        if text == "QStartNoAckMode":
            return b"OK"
        if text.startswith("qXfer:features:read:"):
            return self._features(text[len("qXfer:features:read:") :])
        if text.startswith("qAttached"):
            return b"1"
        if text == "qC":
            return b"QC1"
        if text == "qfThreadInfo":
            return b"m1"
        if text == "qsThreadInfo":
            return b"l"
        if text.startswith("qSymbol"):
            return b"OK"
        if text.startswith("vKill"):
            return b"OK"
        return b""  # qTStatus, vCont?, vMustReplyEmpty and everything else this server does not offer

    def _target(self):
        return self.server.target

    def _stop_reply(self) -> bytes:
        try:
            with self.server.lock:
                if not self._target().is_halted():
                    self._target().halt()
        except Exception:
            pass  # GDB still needs a stop reply; reading registers then reports the problem.
        return b"S%02x" % SIGTRAP

    def _read_registers(self) -> bytes:
        try:
            with self.server.lock:
                values = self._target().read_registers()
        except Exception:
            return b"E01"
        return b"".join(struct.pack("<I", value & 0xFFFFFFFF).hex().encode() for value in values)

    def _read_register(self, argument: str) -> bytes:
        try:
            index = int(argument, 16)
        except ValueError:
            return b"E01"
        if not 0 <= index < len(REGISTERS):
            return b"E01"
        reply = self._read_registers()
        return reply if reply.startswith(b"E") else reply[index * 8 : index * 8 + 8]

    @staticmethod
    def _range(argument: str) -> tuple[int, int]:
        address, length = argument.split(",", 1)
        return int(address, 16), int(length, 16)

    def _read_memory(self, argument: str) -> bytes:
        try:
            address, length = self._range(argument)
        except ValueError:
            return b"E01"
        length = min(length, (PACKET_SIZE - 8) // 2)
        if length == 0:
            return b""
        try:
            with self.server.lock:
                data = self._target().read_memory(address, length)
        except Exception:
            return b"E01"
        return bytes(data).hex().encode()

    def _write_memory(self, argument: str) -> bytes:
        try:
            where, payload = argument.split(":", 1)
            address, length = self._range(where)
            data = bytes.fromhex(payload)
        except ValueError:
            return b"E01"
        if len(data) != length:
            return b"E01"
        if not data:
            return b"OK"
        try:
            with self.server.lock:
                self._target().write_memory(address, data)
        except Exception:
            return b"E01"
        return b"OK"

    def _continue(self) -> bytes | None:
        try:
            with self.server.lock:
                if self._target().is_halted():
                    self._target().resume()
        except Exception:
            return b"E01"
        self.running = True
        return None  # The stop reply follows Ctrl-C or the target halting.

    def _step(self) -> bytes:
        # No single-stepping: the target stays where it is and GDB sees it stop again.
        return self._stop_reply()

    def _interrupt(self) -> None:
        if not self.running:
            return
        self.running = False
        try:
            with self.server.lock:
                if not self._target().is_halted():
                    self._target().halt()
        except Exception:
            pass
        self._send(b"S%02x" % SIGINT)

    def _check_halted(self) -> None:
        try:
            with self.server.lock:
                halted = self._target().is_halted()
        except Exception:
            return
        if halted:
            self.running = False
            self._send(b"S%02x" % SIGTRAP)

    def _features(self, argument: str) -> bytes:
        annex, _, window = argument.rpartition(":")
        if annex != "target.xml":
            return b"E00"
        try:
            offset, length = self._range(window)
        except ValueError:
            return b"E00"
        chunk = TARGET_XML[offset : offset + length]
        marker = b"l" if offset + length >= len(TARGET_XML) else b"m"
        return marker + _escape(chunk)


def _escape(data: bytes) -> bytes:
    """Binary reply data with the protocol's escape for '#', '$', '}' and '*'."""
    out = bytearray()
    for byte in data:
        if byte in b"#$}*":
            out += bytes((0x7D, byte ^ 0x20))
        else:
            out.append(byte)
    return bytes(out)
