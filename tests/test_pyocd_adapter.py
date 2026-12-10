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


def test_nrf54_workaround_uses_one_valid_buffer():
    region = FlashRegion(start=0, length=0x10000, blocksize=0x1000)
    flash = SimpleNamespace(
        page_buffers=[0x20001000, 0x20001004],
        flash_algo={"load_address": 0x20000000, "instructions": [0] * 40, "begin_stack": 0x20000300},
    )
    region.flash = flash
    backend = PyOcdBackend()
    backend.config = ConnectionConfig(probe_id="mock")
    backend.session = SimpleNamespace(
        target=SimpleNamespace(memory_map=MemoryMap(region, RamRegion(start=0x20000000, length=0x40000)))
    )
    backend._prepare_flash(OperationContext())
    assert flash.page_buffers == [0x20001000]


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
    backend.session = SimpleNamespace(target=Mock())
    backend.program((Segment(0x1000, b"1234"),), True, OperationContext())
    options = factory.call_args.kwargs
    assert options["chip_erase"] == "sector"
    assert options["keep_unwritten"] is True
    assert options["trust_crc"] is False
    loader.add_data.assert_called_once_with(0x1000, b"1234")
    loader.commit.assert_called_once()
