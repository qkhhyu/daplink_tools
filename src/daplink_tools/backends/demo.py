from __future__ import annotations

import struct
import time

from daplink_tools.core.models import (
    ConnectionConfig,
    EraseUnit,
    OperationContext,
    Region,
    Segment,
    ToolError,
)


class DemoBackend:
    """Explicit, deterministic in-memory adapter. Never imports USB or pyOCD."""

    def __init__(self):
        self.connected = False
        self.config = None
        self.state = "RUNNING"
        self._regions = [
            Region("RRAM", 0, 0x17D000, "flash", erasable=True, blocksize=4096),
            Region("UICR", 0x00FFD000, 0x1000, "flash", writable=False, blocksize=4),
            Region("RAM", 0x20000000, 0x40000, "ram"),
        ]
        self._memory = {
            0: bytearray(b"\xff" * 0x17D000),
            0x00FFD000: bytearray(b"\xff" * 0x1000),
            0x20000000: bytearray(0x40000),
        }
        self._rtt_boot = 0
        self._rtt_heartbeat = 0.0
        self._init_rtt()

    def discover(self) -> list[dict]:
        return [{"id": "DEMO-CMSIS-DAP-001", "description": "模拟探针 · 不访问硬件"}]

    def targets(self) -> list[str]:
        return ["nrf54l", "cortex_m"]

    def connect(self, config: ConnectionConfig) -> dict:
        if config.probe_id != "DEMO-CMSIS-DAP-001":
            raise ToolError("模拟探针不存在")
        self.config, self.connected = config, True
        if config.connect_mode != "attach":
            self.state = "HALTED"
        return self.info()

    def disconnect(self) -> None:
        self.connected, self.config = False, None

    @staticmethod
    def is_transport_error(error: Exception) -> bool:
        return isinstance(error, OSError)  # Simulated transfer failures; no pyOCD import.

    def info(self) -> dict:
        return {
            "backend": "DEMO · 不访问硬件",
            "target": "nRF54L15 (模拟)",
            "probe_id": "DEMO-CMSIS-DAP-001",
            "probe": "模拟探针 · 不访问硬件",
            "frequency": self.config.frequency if self.config else 0,
            "connect_mode": self.config.connect_mode if self.config else "",
            "reset_type": self.config.reset_type if self.config else "",
            "state": self.state,
            "regions": [region.to_dict() for region in self._regions],
            "capabilities": [
                "program",
                "verify",
                "read",
                "write",
                "erase_range",
                "erase_all",
                "control",
                "rtt",
            ],
        }

    def regions(self) -> list[Region]:
        return self._regions

    def _locate(self, address: int, length: int):
        for region in self._regions:
            if region.start <= address and address + length <= region.end:
                return self._memory[region.start], address - region.start
        raise ToolError("地址超出模拟内存")

    def erase_units(self, address: int, length: int) -> list[EraseUnit]:
        if address < 0 or address + length > self._regions[0].end:
            raise ToolError("擦除范围不在模拟 Flash 内")
        first = address // 4096 * 4096
        return [EraseUnit(addr, 4096, self._regions[0].name) for addr in range(first, address + length, 4096)]

    def read(self, address: int, length: int) -> bytes:
        memory, offset = self._locate(address, length)
        return bytes(memory[offset : offset + length])

    def halt(self) -> None:
        self.state = "HALTED"

    def program(self, segments: tuple[Segment, ...], preserve: bool, ctx: OperationContext) -> None:
        self.halt()
        if not preserve:
            units = {
                unit.address: unit
                for segment in segments
                for unit in self.erase_units(segment.address, len(segment.data))
            }
            self.erase(list(units.values()), ctx)
        for index, segment in enumerate(segments):
            ctx.check_cancel()
            memory, offset = self._locate(segment.address, len(segment.data))
            memory[offset : offset + len(segment.data)] = segment.data
            ctx.progress("擦写", (index + 1) / len(segments))

    def write_ram(self, address: int, data: bytes) -> None:
        memory, offset = self._locate(address, len(data))
        memory[offset : offset + len(data)] = data

    def erase(self, units: list[EraseUnit], ctx: OperationContext) -> None:
        self.halt()
        for index, unit in enumerate(units):
            ctx.check_cancel()
            memory, offset = self._locate(unit.address, unit.size)
            memory[offset : offset + unit.size] = b"\xff" * unit.size
            ctx.progress("擦除", (index + 1) / len(units))

    def erase_chip(self, ctx: OperationContext) -> None:
        self.erase(self.erase_units(0, self._regions[0].length), ctx)

    def control(self, action: str, reset_type: str) -> dict:
        if action not in {"halt", "resume", "reset", "reset_halt"}:
            raise ToolError("未知目标控制操作")
        self.state = "HALTED" if action in {"halt", "reset_halt"} else "RUNNING"
        if action in {"reset", "reset_halt"}:
            self._init_rtt()
        return {"action": action, "state": self.state}

    def _init_rtt(self) -> None:
        """32-bit demo firmware, laid out exactly like a target RTT control block."""
        from daplink_tools.rtt.memory import DESCRIPTOR, HEADER, RTT_ID

        self._rtt_boot += 1
        address = 0x20010000
        self.write_ram(address, HEADER.pack(RTT_ID, 2, 1))
        for index, (name, buffer) in enumerate(
            [(b"Terminal\0", 0x20011000), (b"Events\0", 0x20012000), (b"Terminal\0", 0x20013000)]
        ):
            name_address = 0x20010100 + index * 32
            self.write_ram(name_address, name)
            self.write_ram(buffer, bytes(4096))
            self.write_ram(
                address + HEADER.size + index * DESCRIPTOR.size,
                DESCRIPTOR.pack(name_address, buffer, 4096, 0, 0, 0),
            )
        self._rtt_push(0, f"[INF] Demo boot {self._rtt_boot}; RTT ready\n".encode())
        self._rtt_heartbeat = time.monotonic()

    def _rtt_push(self, channel: int, data: bytes) -> int:
        desc = 0x20010000 + 24 + channel * 24
        words = list(struct.unpack("<6I", self.read(desc, 24)))
        _, buffer, size, write, read, _ = words
        count = min(len(data), (read - write - 1) % size)
        first = min(count, size - write)
        self.write_ram(buffer + write, data[:first])
        self.write_ram(buffer, data[first:count])
        self.write_ram(desc + 12, struct.pack("<I", (write + count) % size))
        return count

    def rtt_tick(self) -> None:
        if self.state != "RUNNING":
            return
        desc = 0x20010000 + 24 + 2 * 24
        _, buffer, size, write, read, _ = struct.unpack("<6I", self.read(desc, 24))
        count = (write - read) % size
        if count:
            first = min(count, size - read)
            data = self.read(buffer + read, first)
            if first < count:
                data += self.read(buffer, count - first)
            self.write_ram(desc + 16, struct.pack("<I", write))
            self._rtt_push(0, b"[ECHO] " + data)
        now = time.monotonic()
        if now - self._rtt_heartbeat >= 1:
            self._rtt_push(1, b"[DBG] heartbeat\n")
            self._rtt_heartbeat = now
