"""Bounded memory access to the RTT v1 32-bit control block and SPSC ring buffers.

Only the backend's owner thread calls this module. No target reset, halt, or resume is performed.
"""

from __future__ import annotations

import struct
from dataclasses import asdict, dataclass

from daplink_tools.backends.base import Backend
from daplink_tools.core.models import ToolError, address_range

RTT_ID = b"SEGGER RTT\0\0\0\0\0\0"
HEADER = struct.Struct("<16sii")
DESCRIPTOR = struct.Struct("<6I")
MAX_CHANNELS = 16
MAX_BUFFER = 1024 * 1024
CHUNK_SIZE = 4096


class InvalidControlBlock(ToolError):
    pass


@dataclass(frozen=True)
class Channel:
    index: int
    direction: str
    descriptor: int
    name: str
    buffer: int
    size: int
    flags: int

    @property
    def active(self) -> bool:
        return self.buffer != 0 and self.size >= 2

    def to_dict(self) -> dict:
        return {**asdict(self), "active": self.active}


class RttMemory:
    def __init__(self, backend: Backend):
        self.backend = backend
        self.last_access: dict | None = None

    def region(self, address: int, length: int, ram: bool = True):
        try:
            _, end = address_range(address, length)
        except ToolError as exc:
            raise InvalidControlBlock(str(exc)) from exc
        region = next((r for r in self.backend.regions() if r.start <= address and end <= r.end), None)
        if (
            region is None
            or not region.readable
            or (ram and (region.kind != "ram" or not region.writable))
            or (not ram and region.kind not in {"flash", "ram"})
        ):
            raise InvalidControlBlock(
                f"RTT 地址 0x{address:08X} + {length} 不在允许的{'可读写 RAM' if ram else '内存'}中"
            )
        return region

    def read(self, address: int, length: int, ram: bool = True) -> bytes:
        self.region(address, length, ram)
        self.last_access = {"operation": "read", "address": address, "length": length}
        raw = self.backend.read(address, length)
        if len(raw) != length:
            raise InvalidControlBlock("RTT 读取长度不完整")
        return bytes(raw)

    def write(self, address: int, data: bytes) -> None:
        if data:
            self.region(address, len(data))
            self.last_access = {"operation": "write", "address": address, "length": len(data)}
            self.backend.write_ram(address, data)

    def name(self, address: int, default: str) -> str:
        if not address:
            return default
        try:
            region = self.region(address, 1, ram=False)
            raw = self.read(address, min(128, region.end - address), ram=False)
            return raw.split(b"\0", 1)[0].decode("utf-8", "replace") or default
        except InvalidControlBlock:
            return default

    def header(self, address: int) -> tuple[int, int]:
        if address % 4:
            raise InvalidControlBlock("RTT 控制块地址必须按 4 字节对齐")
        identifier, up, down = HEADER.unpack(self.read(address, HEADER.size))
        if (
            identifier != RTT_ID
            or not 0 <= up <= MAX_CHANNELS
            or not 0 <= down <= MAX_CHANNELS
            or up + down == 0
        ):
            raise InvalidControlBlock("RTT 控制块尚未初始化，或通道数量无效")
        self.region(address, HEADER.size + (up + down) * DESCRIPTOR.size)
        return up, down

    def channels(self, address: int) -> tuple[list[Channel], list[Channel]]:
        up_count, down_count = self.header(address)
        result = []
        for index in range(up_count + down_count):
            desc = address + HEADER.size + index * DESCRIPTOR.size
            direction = "up" if index < up_count else "down"
            number = index if direction == "up" else index - up_count
            name_ptr, buffer, size, write, read, flags = DESCRIPTOR.unpack(self.read(desc, DESCRIPTOR.size))
            if buffer == 0 and size == 0:
                result.append(Channel(number, direction, desc, f"{direction}{number}", 0, 0, flags))
                continue
            if not buffer or not 2 <= size <= MAX_BUFFER or write >= size or read >= size:
                raise InvalidControlBlock(f"RTT {direction}{number} 描述符无效")
            self.region(buffer, size)
            control_end = address + HEADER.size + (up_count + down_count) * DESCRIPTOR.size
            if buffer < control_end and buffer + size > address:
                raise InvalidControlBlock("RTT 通道缓冲区与控制块重叠")
            result.append(
                Channel(
                    number, direction, desc, self.name(name_ptr, f"{direction}{number}"), buffer, size, flags
                )
            )
        # Two producers sharing a buffer would make offset updates unsafe.
        spans = sorted((c.buffer, c.buffer + c.size) for c in result if c.active)
        if any(previous[1] > current[0] for previous, current in zip(spans, spans[1:])):
            raise InvalidControlBlock("RTT 通道缓冲区相互重叠")
        return result[:up_count], result[up_count:]

    def offsets(self, channel: Channel) -> tuple[int, int]:
        # Re-read the descriptor before every use, including after firmware reinitialisation.
        _, buffer, size, write, read, flags = DESCRIPTOR.unpack(
            self.read(channel.descriptor, DESCRIPTOR.size)
        )
        if (buffer, size, flags) != (channel.buffer, channel.size, channel.flags):
            raise InvalidControlBlock("RTT 通道布局已改变，需要重新定位")
        if not channel.active or write >= size or read >= size:
            raise InvalidControlBlock("RTT 通道偏移无效")
        return write, read

    def read_up(self, channel: Channel, limit: int = CHUNK_SIZE) -> bytes:
        if not channel.active:
            return b""
        write, read = self.offsets(channel)
        count = min((write - read) % channel.size, limit)
        if not count:
            return b""
        first = min(count, channel.size - read)
        data = self.read(channel.buffer + read, first)
        if first < count:
            data += self.read(channel.buffer, count - first)
        # Commit only RdOff. Writing a snapshot of both offsets would overwrite the producer's WrOff.
        self.write(channel.descriptor + 16, struct.pack("<I", (read + count) % channel.size))
        return data

    def write_down(self, channel: Channel, data: bytes) -> int:
        if not channel.active:
            return 0
        write, read = self.offsets(channel)
        count = min(len(data), (read - write - 1) % channel.size, CHUNK_SIZE)
        if not count:
            return 0
        first = min(count, channel.size - write)
        self.write(channel.buffer + write, data[:first])
        if first < count:
            self.write(channel.buffer, data[first:count])
        # The final offset update publishes bytes after the data writes have been flushed by the adapter.
        self.write(channel.descriptor + 12, struct.pack("<I", (write + count) % channel.size))
        return count


class ControlBlockSearch:
    """Incremental RAM search, with overlap so signatures spanning two reads are found."""

    def __init__(self, memory: RttMemory, ranges: list[tuple[int, int]]):
        self.memory, self.ranges = memory, ranges
        self.reset()

    def reset(self) -> None:
        self.index, self.offset, self.carry = 0, 0, b""

    def step(self, budget: int = 16384) -> int | None:
        while self.index < len(self.ranges) and budget > 0:
            start, length = self.ranges[self.index]
            count = min(CHUNK_SIZE, length - self.offset, budget)
            raw = self.memory.read(start + self.offset, count)
            combined = self.carry + raw
            base = start + self.offset - len(self.carry)
            position = 0
            while (position := combined.find(RTT_ID, position)) >= 0:
                address = base + position
                position += 1
                try:
                    self.memory.channels(address)
                    return address
                except InvalidControlBlock:
                    continue
            self.carry = combined[-(len(RTT_ID) - 1) :]
            self.offset += count
            budget -= count
            if self.offset == length:
                self.index += 1
                self.offset, self.carry = 0, b""
        return None

    @property
    def complete(self) -> bool:
        return self.index == len(self.ranges)
