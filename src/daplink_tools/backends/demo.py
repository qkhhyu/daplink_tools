from __future__ import annotations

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
            "capabilities": ["program", "verify", "read", "write", "erase_range", "erase_all", "control"],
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
        return {"action": action, "state": self.state}
