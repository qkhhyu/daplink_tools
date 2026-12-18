import struct

import pytest

from daplink_tools.core.models import Region
from daplink_tools.rtt.memory import (
    DESCRIPTOR,
    HEADER,
    RTT_ID,
    ControlBlockSearch,
    InvalidControlBlock,
    RttMemory,
)

RAM = 0x20000000


class MemoryTarget:
    """Only memory transfers; no USB or target execution methods exist here."""

    def __init__(self):
        self.ram = bytearray(0x20000)
        self.flash = bytearray(4096)
        self.writes = []

    def regions(self):
        return [Region("RAM", RAM, len(self.ram), "ram"), Region("FLASH", 0, len(self.flash), "flash")]

    def read(self, address, length):
        memory, offset = (self.ram, address - RAM) if address >= RAM else (self.flash, address)
        assert 0 <= offset and offset + length <= len(memory)
        return bytes(memory[offset : offset + length])

    def write_ram(self, address, data):
        assert RAM <= address and address + len(data) <= RAM + len(self.ram)
        self.ram[address - RAM : address - RAM + len(data)] = data
        self.writes.append((address, bytes(data)))


def install(target, address=RAM + 0x100, up=1, down=1, size=32):
    target.write_ram(address, HEADER.pack(RTT_ID, up, down))
    for index in range(up + down):
        buffer = RAM + 0x4000 + index * 0x1000
        target.write_ram(
            address + HEADER.size + index * DESCRIPTOR.size, DESCRIPTOR.pack(0, buffer, size, 0, 0, 0)
        )
    return address


def produce(target, channel, data):
    write, read = struct.unpack("<II", target.read(channel.descriptor + 12, 8))
    assert len(data) <= (read - write - 1) % channel.size
    first = min(len(data), channel.size - write)
    target.write_ram(channel.buffer + write, data[:first])
    target.write_ram(channel.buffer, data[first:])
    target.write_ram(channel.descriptor + 12, struct.pack("<I", (write + len(data)) % channel.size))


def test_up_channel_wrap_updates_only_the_consumer_offset():
    target = MemoryTarget()
    address = install(target, size=8)
    memory = RttMemory(target)
    channel = memory.channels(address)[0][0]
    target.write_ram(channel.descriptor + 12, struct.pack("<II", 6, 6))
    produce(target, channel, b"ABCDE")
    target.writes.clear()
    assert memory.read_up(channel, 3) == b"ABC"
    assert target.writes == [(channel.descriptor + 16, struct.pack("<I", 1))]
    assert memory.read_up(channel) == b"DE"
    assert memory.read_up(channel) == b""


def test_down_channel_keeps_a_sentinel_byte_and_returns_partial_count():
    target = MemoryTarget()
    memory = RttMemory(target)
    channel = memory.channels(install(target, size=8))[1][0]
    assert memory.write_down(channel, b"0123456789") == 7
    assert memory.write_down(channel, b"X") == 0
    target.write_ram(channel.descriptor + 16, struct.pack("<I", 6))
    assert memory.write_down(channel, b"ABCDE") == 5
    assert target.read(channel.buffer, 8) == b"BCDE456A"
    assert struct.unpack("<II", target.read(channel.descriptor + 12, 8)) == (4, 6)


@pytest.mark.parametrize("field,value", [(1, 0x40000000), (2, 0xFFFFFFFF), (3, 99), (4, 99)])
def test_invalid_channel_descriptors_never_write_memory(field, value):
    target = MemoryTarget()
    address = install(target)
    desc = address + HEADER.size
    words = list(DESCRIPTOR.unpack(target.read(desc, DESCRIPTOR.size)))
    words[field] = value
    target.write_ram(desc, DESCRIPTOR.pack(*words))
    target.writes.clear()
    with pytest.raises(InvalidControlBlock):
        RttMemory(target).channels(address)
    assert not target.writes


def test_reinitialised_descriptor_is_not_used_with_old_offsets():
    target = MemoryTarget()
    memory = RttMemory(target)
    channel = memory.channels(install(target))[0][0]
    target.write_ram(channel.descriptor + 4, struct.pack("<I", channel.buffer + 128))
    target.writes.clear()
    with pytest.raises(InvalidControlBlock, match="布局"):
        memory.read_up(channel)
    assert not target.writes


def test_search_handles_a_signature_split_across_two_chunks_and_ignores_fake_ids():
    target = MemoryTarget()
    target.write_ram(RAM + 128, HEADER.pack(RTT_ID, -1, 1000))
    address = install(target, RAM + 4092)
    search = ControlBlockSearch(RttMemory(target), [(RAM, len(target.ram))])
    assert search.step(4096) is None
    assert search.step(4096) == address


def test_control_block_counts_and_buffer_overlap_are_bounded():
    target = MemoryTarget()
    address = install(target)
    target.write_ram(address + HEADER.size + 4, struct.pack("<I", address))
    with pytest.raises(InvalidControlBlock, match="重叠"):
        RttMemory(target).channels(address)
    target.write_ram(address, HEADER.pack(RTT_ID, 0x10000000, 0))
    with pytest.raises(InvalidControlBlock):
        RttMemory(target).channels(address)


def test_channel_names_can_live_in_flash_and_disabled_channels_are_reported():
    target = MemoryTarget()
    address = install(target)
    target.flash[32:41] = b"Terminal\0"
    target.write_ram(address + HEADER.size, struct.pack("<I", 32))
    target.write_ram(address + HEADER.size + DESCRIPTOR.size, DESCRIPTOR.pack(0, 0, 0, 0, 0, 0))
    up, down = RttMemory(target).channels(address)
    assert up[0].name == "Terminal"
    assert down[0].active is False


def test_short_reads_and_cross_boundary_buffers_are_rejected():
    target = MemoryTarget()
    memory = RttMemory(target)
    with pytest.raises(InvalidControlBlock):
        memory.region(RAM + len(target.ram) - 1, 2)
    target.read = lambda *args: b""
    with pytest.raises(InvalidControlBlock, match="不完整"):
        memory.header(RAM)
