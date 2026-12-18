import errno
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from pyocd.core.memory_map import FlashRegion, MemoryMap, RamRegion

from daplink_tools.backends.probe_registry import ProbeRegistry
from daplink_tools.backends.pyocd_backend import PyOcdBackend
from daplink_tools.core.models import ConnectionConfig, OperationContext, ToolError
from daplink_tools.core.probes import driver_status


class FakeDriver:
    """Stands in for a pyOCD probe plugin; tests never enumerate the machine's USB probes."""

    def __init__(self, probe_type, probes=()):
        self.probe_type, self.found = probe_type, list(probes)

    def status(self):
        return driver_status(self.probe_type)

    def probes(self):
        return list(self.found)


def probe(unique_id, description="Probe", protocols=None):
    return SimpleNamespace(unique_id=unique_id, description=description, supported_wire_protocols=protocols)


def opened(monkeypatch, config, probes, *, failure=None):
    """Connect through a fake registry; returns the session options and the Session mock."""
    from pyocd.core.session import Session

    session = Mock(spec=Session)
    if failure is not None:
        session.open.side_effect = failure
    factory = Mock(return_value=session)
    monkeypatch.setattr("pyocd.core.session.Session", factory)
    registry = ProbeRegistry(
        [FakeDriver("cmsisdap", probes.get("cmsisdap", ())), FakeDriver("jlink", probes.get("jlink", ()))]
    )
    backend = PyOcdBackend(registry)
    monkeypatch.setattr(backend, "info", lambda: {"connected": True})
    backend.connect(config)
    return backend, factory, session


def test_connection_disables_auto_erase_and_implicit_project_scripts(monkeypatch):
    backend, factory, session = opened(
        monkeypatch, ConnectionConfig(probe_id="EXACT-ID"), {"cmsisdap": [probe("EXACT-ID")]}
    )
    options = factory.call_args.kwargs["options"]
    assert options["auto_unlock"] is False
    assert options["resume_on_disconnect"] is False
    assert options["no_config"] is True
    assert options["cache.read_code_from_elf"] is False
    assert options["dap_protocol"] == "swd"
    assert not any(key.startswith("jlink.") for key in options)
    assert list(Path(options["project_dir"]).iterdir()) == []
    session.open.assert_called_once()
    backend.disconnect()
    session.close.assert_called_once()


def test_jlink_never_powers_the_target_or_opens_dialogs(monkeypatch):
    cmsis, jlink = probe("123456789", "CMSIS-DAP"), probe("123456789", "Segger J-Link")
    config = ConnectionConfig(probe_id="123456789", probe_type="jlink")
    _, factory, _ = opened(monkeypatch, config, {"cmsisdap": [cmsis], "jlink": [jlink]})
    assert factory.call_args.args[0] is jlink  # The same serial number on another driver is another probe.
    options = factory.call_args.kwargs["options"]
    assert options["jlink.power"] is False
    assert options["jlink.non_interactive"] is True
    assert "jlink.device" not in options  # pyOCD's own target support, not a SEGGER device name
    assert options["dap_protocol"] == "swd"


def test_probe_selection_never_uses_partial_match(monkeypatch):
    with pytest.raises(ToolError, match="ABC") as error:
        opened(monkeypatch, ConnectionConfig(probe_id="ABC"), {"cmsisdap": [probe("ABCD")]})
    assert error.value.code == "PROBE_NOT_FOUND"
    assert error.value.details == {"backend": "pyocd", "probe_type": "cmsisdap", "probe_id": "ABC"}


def test_two_probes_with_one_serial_number_are_never_guessed(monkeypatch):
    with pytest.raises(ToolError) as error:
        opened(monkeypatch, ConnectionConfig(probe_id="SAME"), {"cmsisdap": [probe("SAME"), probe("SAME")]})
    assert error.value.code == "PROBE_ID_AMBIGUOUS"


class UsbError(Exception):
    def __init__(self, message, code):
        super().__init__(message)
        self.backend_error_code = code


@pytest.mark.parametrize(
    "failure",
    [OSError(errno.EBUSY, "Device or resource busy"), UsbError("[Errno 16] Resource busy", -6)],
    ids=["errno", "libusb"],
)
def test_a_probe_the_driver_reports_busy_says_so(monkeypatch, failure):
    with pytest.raises(ToolError, match="占用") as error:
        opened(monkeypatch, ConnectionConfig(probe_id="P1"), {"cmsisdap": [probe("P1")]}, failure=failure)
    assert error.value.code == "PROBE_BUSY"
    assert error.value.details["probe_id"] == "P1"


def test_other_connect_failures_keep_their_reason_and_are_not_called_busy(monkeypatch):
    failure = RuntimeError("No ACK received")
    with pytest.raises(ToolError, match="No ACK received") as error:
        opened(monkeypatch, ConnectionConfig(probe_id="P1"), {"cmsisdap": [probe("P1")]}, failure=failure)
    assert error.value.code == "TARGET_CONNECT_FAILED"
    assert error.value.details["reason"] == "No ACK received"
    assert error.value.__cause__ is failure


def test_info_reports_the_identity_and_does_not_invent_the_actual_clock(monkeypatch):
    import enum

    import pyocd

    Protocol = enum.Enum("Protocol", "DEFAULT SWD JTAG")
    backend = PyOcdBackend(ProbeRegistry([]))
    backend.config = ConnectionConfig(probe_id="123:456", probe_type="jlink", frequency=4_000_000)
    target = Mock(part_number="nRF54L15", memory_map=MemoryMap())
    target.get_state.return_value = SimpleNamespace(name="RUNNING")
    backend.session = SimpleNamespace(
        target=target,
        probe=probe("123:456", "Segger J-Link", [Protocol.DEFAULT, Protocol.SWD, Protocol.JTAG]),
    )
    info = backend.info()
    assert info["backend"] == f"pyOCD {pyocd.__version__}" and info["backend_id"] == "pyocd"
    assert (info["probe_type"], info["probe_id"], info["probe_key"]) == ("jlink", "123:456", "jlink:123:456")
    assert info["frequency"] == 4_000_000 and info["actual_frequency"] is None
    assert info["transport_capabilities"] == ["swd", "jtag"]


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
