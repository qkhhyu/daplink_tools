from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from pyocd.core.memory_map import FlashRegion, MemoryMap, RamRegion

from daplink_tools.backends.pyocd_backend import PyOcdBackend
from daplink_tools.core.models import ConnectionConfig, OperationContext, ToolError


def test_connection_disables_auto_erase_and_implicit_project_scripts(monkeypatch):
    from pyocd.core.session import Session
    from pyocd.probe.aggregator import DebugProbeAggregator

    probe = SimpleNamespace(unique_id="EXACT-ID")
    session = Mock(spec=Session)
    factory = Mock(return_value=session)
    monkeypatch.setattr(DebugProbeAggregator, "get_all_connected_probes", lambda *args: [probe])
    monkeypatch.setattr("pyocd.core.session.Session", factory)
    backend = PyOcdBackend()
    monkeypatch.setattr(backend, "info", lambda: {"connected": True})
    backend.connect(ConnectionConfig(probe_id="EXACT-ID"))
    options = factory.call_args.kwargs["options"]
    assert options["auto_unlock"] is False
    assert options["resume_on_disconnect"] is False
    assert options["no_config"] is True
    assert options["cache.read_code_from_elf"] is False
    from pathlib import Path

    assert list(Path(options["project_dir"]).iterdir()) == []
    session.open.assert_called_once()
    backend.disconnect()
    session.close.assert_called_once()


def test_probe_selection_never_uses_partial_match(monkeypatch):
    from pyocd.probe.aggregator import DebugProbeAggregator

    monkeypatch.setattr(
        DebugProbeAggregator, "get_all_connected_probes", lambda *args: [SimpleNamespace(unique_id="ABCD")]
    )
    with pytest.raises(ToolError, match="序列号"):
        PyOcdBackend().connect(ConnectionConfig(probe_id="ABC"))


ALGO = {"load_address": 0x20000000, "instructions": [0] * 40, "begin_stack": 0x20000300}


def prepare_buffers(buffers, ram_length=0x40000):
    region = FlashRegion(start=0, length=0x10000, blocksize=0x1000)
    flash = SimpleNamespace(page_buffers=list(buffers), flash_algo=dict(ALGO), double_buffer_supported=True)
    region.flash = flash
    backend = PyOcdBackend()
    backend.config = ConnectionConfig(probe_id="mock")
    backend.session = SimpleNamespace(
        target=SimpleNamespace(memory_map=MemoryMap(region, RamRegion(start=0x20000000, length=ram_length)))
    )
    events = []
    backend._prepare_flash(OperationContext(emit=events.append))
    return flash, [event["message"] for event in events]


@pytest.mark.parametrize(
    "buffers",
    [[0x20001000, 0x20001004], [0x200000B0, 0x200000B4]],
    ids=["nrf54l15-overlapping", "nrf54lm20a-inside-stack"],
)
def test_unsafe_page_buffers_move_after_the_algorithm_and_keep_double_buffering(buffers):
    flash, messages = prepare_buffers(buffers)
    assert flash.page_buffers == [0x20001000, 0x20002000]
    assert flash.double_buffer_supported is True
    assert "页缓冲兼容处理" in messages[0]


def test_valid_page_buffers_are_left_alone():
    flash, messages = prepare_buffers([0x20003000, 0x20004000])
    assert flash.page_buffers == [0x20003000, 0x20004000]
    assert flash.double_buffer_supported is True
    assert not messages


def test_small_ram_falls_back_to_one_page_buffer():
    flash, _ = prepare_buffers([0x20001000, 0x20001004], ram_length=0x2000)
    assert flash.page_buffers == [0x20001000]
    assert flash.double_buffer_supported is False


def test_programming_is_refused_when_no_page_buffer_fits():
    with pytest.raises(ToolError, match="页缓冲区"):
        prepare_buffers([0x20001000, 0x20001004], ram_length=0x1000)


def test_unerasable_configuration_region_is_excluded_from_full_erase():
    region = FlashRegion(start=0, length=0x1000, blocksize=0x1000)
    config = FlashRegion(start=0xFFD000, length=0x1000, blocksize=4, is_erasable=False)
    region.flash, config.flash = Mock(), Mock()
    backend = PyOcdBackend()
    backend.session = SimpleNamespace(target=SimpleNamespace(memory_map=MemoryMap(region, config)))
    assert backend._flash_regions() == [region]
    assert backend.regions()[1].writable is False
    with pytest.raises(ToolError):
        backend.erase_units(0xFFD000, 4)


def test_programming_forces_sector_strategy_and_neighbor_preservation(monkeypatch):
    from daplink_tools.core.models import Segment

    loader = Mock()
    factory = Mock(return_value=loader)
    monkeypatch.setattr("pyocd.flash.loader.MemoryLoader", factory)
    backend = PyOcdBackend()
    backend.config = ConnectionConfig(probe_id="mock", target="cortex_m")
    backend.session = SimpleNamespace(target=Mock(memory_map=MemoryMap()))
    backend.program((Segment(0x1000, b"1234"),), True, OperationContext())
    options = factory.call_args.kwargs
    assert options["chip_erase"] == "sector"
    assert options["keep_unwritten"] is True
    assert options["trust_crc"] is False
    loader.add_data.assert_called_once_with(0x1000, b"1234")
    loader.commit.assert_called_once()


def simulated_nrf54(monkeypatch, memory: bytearray):
    """pyOCD's real Flash, loader and builder for nRF54L15 on a simulated target.

    Only probe transfers and algorithm execution are replaced. As on the chip, the algorithm reads
    its page buffer while it runs, that is after the builder has loaded the next page.
    """
    from pyocd.flash.flash import Flash
    from pyocd.target.builtin.target_nRF54L15 import FLASH_ALGO

    ram = bytearray(0x40000)

    def write(address, data):
        assert 0x20000000 <= address and address + len(data) <= 0x20040000, f"write to 0x{address:08X}"
        ram[address - 0x20000000 : address - 0x20000000 + len(data)] = bytes(data)

    region = FlashRegion(start=0, length=len(memory), blocksize=4096)
    target = SimpleNamespace(
        memory_map=MemoryMap(region, RamRegion(start=0x20000000, length=len(ram))),
        selected_core=SimpleNamespace(node_name=None),
        debug_sequence_delegate=None,
        halt=Mock(),
        flush=Mock(),
        read_memory_block8=lambda address, size: list(memory[address : address + size]),
        write_memory_block8=write,
    )
    session = SimpleNamespace(
        target=target,
        board=SimpleNamespace(target=target),
        notify=Mock(),
        options={"flash.timeout.program": 1},
    )
    target.session = session
    flash = Flash(target, deepcopy(FLASH_ALGO))
    flash.region, region.flash = region, flash
    for name in ("init", "uninit", "cleanup"):
        monkeypatch.setattr(flash, name, Mock())
    started, running = [], []

    def start(buffer_number, address):
        started.append(address)
        running.append((flash.page_buffers[buffer_number], address))

    def complete(timeout=None):
        buffer, address = running.pop()
        memory[address : address + 4096] = ram[buffer - 0x20000000 : buffer - 0x20000000 + 4096]
        return 0

    def erase_sector(address):
        memory[address : address + 4096] = b"\xff" * 4096

    def program_page(address, data):
        memory[address : address + len(data)] = bytes(data)

    monkeypatch.setattr(flash, "start_program_page_with_buffer", start)
    monkeypatch.setattr(flash, "wait_for_completion", complete)
    monkeypatch.setattr(flash, "erase_sector", erase_sector)
    monkeypatch.setattr(flash, "program_page", program_page)
    backend = PyOcdBackend()
    backend.config, backend.session = ConnectionConfig(probe_id="mock"), session
    return backend, flash, started


def test_simulated_target_reproduces_the_overlapping_buffer_corruption(monkeypatch):
    from daplink_tools.core.models import Segment

    memory = bytearray(b"\xff" * 0x10000)
    backend, flash, _ = simulated_nrf54(monkeypatch, memory)
    assert flash.page_buffers[1] - flash.page_buffers[0] == 4  # pyOCD's own nRF54L15 layout
    monkeypatch.setattr(backend, "_prepare_flash", lambda ctx: None)
    payload = bytes(range(256)) * 32
    backend.program((Segment(0, payload),), False, OperationContext())
    assert memory[: len(payload)] != payload


@pytest.mark.parametrize("preserve", [True, False])
def test_nrf54_programs_correctly_with_relocated_double_buffers(monkeypatch, preserve):
    from daplink_tools.core.models import Segment

    memory = bytearray(b"\xff" * 0x10000)
    memory[0], memory[0x2FFF] = 0x11, 0x22
    backend, flash, started = simulated_nrf54(monkeypatch, memory)
    payload = bytes(range(256)) * 32 + b"last page"
    for _ in range(2):  # Later operations must stay correct too.
        backend.program((Segment(8, payload),), preserve, OperationContext())
        assert memory[8 : 8 + len(payload)] == payload
        assert memory[0] == (0x11 if preserve else 0xFF)
        assert memory[0x2FFF] == (0x22 if preserve else 0xFF)
    assert flash.page_buffers == [0x20001000, 0x20002000]
    assert flash.is_double_buffering_supported
    assert started == [0, 4096, 8192] * 2  # The double-buffered path really ran.
