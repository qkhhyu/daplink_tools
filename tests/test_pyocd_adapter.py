import errno
import os
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from pyocd.core.memory_map import FlashRegion, MemoryMap, RamRegion

from daplink_tools.backends.probe_registry import ProbeRegistry
from daplink_tools.backends.pyocd_backend import PyOcdBackend
from daplink_tools.core.models import ConnectionConfig, EraseUnit, OperationContext, ToolError
from daplink_tools.core.probes import driver_status
from daplink_tools.core.service import OperationService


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


@pytest.mark.parametrize("fail", [False, True])
def test_session_construction_preserves_relative_output_directory(monkeypatch, tmp_path, fail):
    monkeypatch.chdir(tmp_path)

    def construct(probe, *, auto_open, options):
        os.chdir(options["project_dir"])  # pyOCD Session.__init__
        if fail:
            raise RuntimeError("session failed")
        return Mock()

    monkeypatch.setattr("pyocd.core.session.Session", construct)
    backend = PyOcdBackend(ProbeRegistry([FakeDriver("cmsisdap", [probe("A")])]))
    monkeypatch.setattr(backend, "info", lambda: {})
    config = ConnectionConfig(probe_id="A")
    if fail:
        with pytest.raises(RuntimeError, match="session failed"):
            backend.connect(config)
    else:
        backend.connect(config)
        backend.disconnect()
    assert Path.cwd() == tmp_path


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


def rram_backend(monkeypatch, name="nrf54l"):
    """Use pyOCD's built-in map, geometry and Flash.program_page with simulated target calls."""
    from pyocd.core.target import Target
    from pyocd.flash.flash import Flash
    from pyocd.target import TARGET

    target = Mock(spec=TARGET[name])
    target.memory_map = TARGET[name].MEMORY_MAP.clone()
    target.session = SimpleNamespace(options={"flash.timeout.program": 1})
    target.get_state.return_value = Target.State.HALTED
    region = target.memory_map.get_boot_memory()
    flash = Flash(target, deepcopy(region.algo))
    region.flash, flash.region = flash, region
    memory = bytearray(b"\xff") * region.length
    target.read_memory_block8.side_effect = lambda address, length: memory[address : address + length]
    target.memory_map.get_region_for_address(0xFFD000).flash = Mock(page_buffers=[])
    calls = []

    def init(operation):
        assert target.reset_and_halt.called
        assert operation == flash.Operation.PROGRAM
        flash._active_operation = operation

    def run(pc, address, length, buffer, timeout):
        assert pc == flash.flash_algo["pc_program_page"]
        assert buffer >= flash.begin_stack and length == 4096
        assert address % length == 0 and 0 <= address <= len(memory) - length
        source, data = target.write_memory_block8.call_args.args
        assert source == buffer and data == b"\xff" * length
        calls.append(address)
        memory[address : address + length] = data
        return 0

    monkeypatch.setattr(flash, "init", Mock(side_effect=init))
    monkeypatch.setattr(flash, "cleanup", Mock())
    monkeypatch.setattr(flash, "_call_function_and_wait", run)
    monkeypatch.setattr(flash, "erase_all", Mock(side_effect=AssertionError("would erase configuration")))
    monkeypatch.setattr(flash, "erase_sector", Mock(side_effect=AssertionError("erases only one word")))
    backend = PyOcdBackend()
    backend.config = ConnectionConfig(probe_id="test", target=name, reset_type="system")
    backend.session = SimpleNamespace(target=target)
    return backend, memory, flash, calls


@pytest.mark.parametrize("name", ["nrf54l", "nrf54lm20a"])
def test_rram_erase_all_clears_main_memory_without_hardware_eraseall(monkeypatch, name):
    from pyocd.core.target import Target

    backend, memory, flash, calls = rram_backend(monkeypatch, name)
    memory[0] = memory[0xC808] = memory[-1] = 0
    service = OperationService(backend)
    plan = service.prepare({"kind": "erase_all"})
    assert plan["erase_ranges"] == [{"address": 0, "length": len(memory)}]
    backend.target.reset_and_halt.assert_not_called()
    result = service.execute(plan["token"], OperationContext())
    assert result["state"] == "HALTED" and memory == b"\xff" * len(memory)
    assert calls == [0, 0xC000, len(memory) - 4096]
    backend.target.reset_and_halt.assert_called_once_with(Target.ResetType.SYSTEM)
    backend.target.mass_erase.assert_not_called()
    flash.cleanup.assert_called_once()


def test_rram_scans_after_reset_and_skips_programming_if_already_blank(monkeypatch):
    backend, memory, flash, calls = rram_backend(monkeypatch)
    memory[0xC808] = 0x42

    def reset(reset_type):
        memory[0xC808] = 0xFF

    backend.target.reset_and_halt.side_effect = reset
    service = OperationService(backend)
    plan = service.prepare({"kind": "erase_all"})
    service.execute(plan["token"], OperationContext())
    flash.init.assert_not_called()
    assert not calls and memory[0xC808] == 0xFF


def test_rram_erase_reports_first_residual_byte_after_programming(monkeypatch):
    backend, memory, flash, _ = rram_backend(monkeypatch)
    memory[0xC808] = 0x42
    monkeypatch.setattr(flash, "program_page", Mock())
    service = OperationService(backend)
    plan = service.prepare({"kind": "erase_all"})
    with pytest.raises(ToolError, match="0x0000C808 读回 0x42") as error:
        service.execute(plan["token"], OperationContext())
    assert error.value.code == "ERASE_VERIFY_MISMATCH"
    assert error.value.details == {"address": 0xC808, "expected": 0xFF, "actual": 0x42}
    flash.program_page.assert_called_once()
    backend.target.mass_erase.assert_not_called()


@pytest.mark.parametrize("address, size", [(1, 4096), (0, 4), (0xFFD000, 4096)])
def test_rram_invalid_page_rejected_before_reset(monkeypatch, address, size):
    backend, _, flash, _ = rram_backend(monkeypatch)
    with pytest.raises(ToolError, match="页边界"):
        backend.erase([EraseUnit(address, size, "RRAM")], OperationContext())
    backend.target.reset_and_halt.assert_not_called()
    flash.init.assert_not_called()


def test_rram_range_clears_every_word_only_in_previewed_blocks(monkeypatch):
    backend, memory, _, calls = rram_backend(monkeypatch)
    memory[0xBFFF:0xD001] = b"\x55" * 4098
    service = OperationService(backend)
    plan = service.prepare({"kind": "erase_range", "address": 0xC808, "length": 2})
    service.execute(plan["token"], OperationContext())
    assert calls == [0xC000]
    assert memory[0xBFFF:0xD001] == b"\x55" + b"\xff" * 4096 + b"\x55"


def test_rram_cancel_between_pages_keeps_rest_and_cleans_up(monkeypatch):
    from daplink_tools.core.models import Cancelled

    backend, memory, flash, calls = rram_backend(monkeypatch)
    memory[0] = memory[4096] = 0
    ctx = OperationContext()
    ctx.emit = lambda e: ctx.cancel.set() if e["event"] == "progress" else None
    with pytest.raises(Cancelled):
        backend.erase_chip(ctx)
    assert calls == [0] and memory[4096] == 0
    flash.cleanup.assert_called_once()


def test_rram_erase_refuses_to_program_when_reset_did_not_halt(monkeypatch):
    from pyocd.core.target import Target

    backend, memory, flash, calls = rram_backend(monkeypatch)
    backend.target.get_state.return_value = Target.State.SLEEPING
    memory[0] = 0
    with pytest.raises(ToolError, match="暂停"):
        backend.erase_chip(OperationContext())
    flash.init.assert_not_called()
    assert not calls and memory[0] == 0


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
