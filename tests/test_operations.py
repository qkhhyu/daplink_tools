import base64
from threading import Event

import pytest

from daplink_tools.backends.demo import DemoBackend
from daplink_tools.core.models import Cancelled, OperationContext, ToolError, address_range, number
from daplink_tools.core.service import OperationService


def commit(service, context, **params):
    plan = service.prepare(params)
    return service.execute(plan["token"], context)


@pytest.mark.parametrize("value", [True, 1.2, None, "-1", "0x100000000", "xyz"])
def test_invalid_integer_is_rejected(value):
    with pytest.raises(ToolError):
        number(value)


def test_overflow_and_zero_length_are_rejected():
    for address, length in [(0xFFFFFFFF, 2), (0, 0), (0, 0x1000001)]:
        with pytest.raises(ToolError):
            address_range(address, length)


def test_mutation_requires_connection():
    with pytest.raises(ToolError, match="连接"):
        OperationService(DemoBackend()).prepare({"kind": "erase_all"})


@pytest.mark.parametrize("key", ["reset_before", "run_after", "preserve"])
def test_write_flags_never_coerce_text_to_true(service, key):
    with pytest.raises(ToolError, match=key):
        service.prepare({"kind": "write", "address": 0, "data": "AA", key: "false"})


def test_read_flag_must_be_boolean(service, context):
    params = {"ranges": [{"address": 0, "length": 1}], "halt": "false"}
    with pytest.raises(ToolError, match="halt"):
        service.dispatch("read_ranges", params, context)


def test_cancel_on_final_readback_prevents_run_after(service):
    cancel = Event()
    plan = service.prepare({"kind": "write", "address": 0, "data": "AA", "run_after": True})

    def on_progress(event):
        if event.get("phase") == "读回校验" and event["value"] == 100:
            cancel.set()

    with pytest.raises(Cancelled):
        service.execute(plan["token"], OperationContext(cancel, on_progress))
    assert service.backend.state == "HALTED"
    assert service.backend.read(0, 1) == b"\xaa"


def test_preview_has_no_hardware_mutation(service):
    before = service.backend.read(0, 4096)
    plan = service.prepare({"kind": "write", "address": 4, "data": "AA BB"})
    assert plan["erase_ranges"] == [{"address": 0, "length": 4096}]
    assert service.backend.read(0, 4096) == before
    assert service.backend.state == "RUNNING"


def test_firmware_snapshot_cannot_change_after_review(service, context, tmp_path):
    path = tmp_path / "中文 固件.bin"
    path.write_bytes(b"\x10\x20\x30\x40")
    plan = service.prepare({"kind": "program", "path": str(path), "base_address": 0})
    path.write_bytes(b"bad!")
    result = service.execute(plan["token"], context)
    assert result["verified"]
    assert service.backend.read(0, 4) == b"\x10\x20\x30\x40"
    with pytest.raises(ToolError, match="失效"):
        service.execute(plan["token"], context)


def test_flash_write_preserves_uncovered_bytes_by_default(service, context):
    commit(service, context, kind="write", address=16, data="11 22 33 44")
    commit(service, context, kind="write", address=0, data="AA BB")
    assert service.backend.read(16, 4) == b"\x11\x22\x33\x44"
    commit(service, context, kind="write", address=0, data="CC DD", preserve=False)
    assert service.backend.read(16, 4) == b"\xff" * 4


def test_range_erase_reviews_full_sector_and_verifies_blank(service, context):
    commit(service, context, kind="write", address=4090, data="01 02 03 04 05 06 07 08")
    plan = service.prepare({"kind": "erase_range", "address": 4095, "length": 2})
    assert plan["erase_ranges"] == [{"address": 0, "length": 8192}]
    assert plan["erase_bytes"] == 8192
    service.execute(plan["token"], context)
    assert service.backend.read(0, 8192) == b"\xff" * 8192
    assert service.backend.state == "HALTED"


def test_erase_all_verifies_flash_without_touching_ram(service, context):
    commit(service, context, kind="write", address=0, data="01 02")
    commit(service, context, kind="write", address=0x20000000, data="AA BB")
    commit(service, context, kind="erase_all")
    assert service.backend.read(0, 2) == b"\xff\xff"
    assert service.backend.read(0x20000000, 2) == b"\xaa\xbb"


@pytest.mark.parametrize("address,length", [(0x40000000, 4), (0x17CFFF, 2), (0xFFFFFFFE, 4)])
def test_unmapped_or_overflow_reads_fail_before_access(service, context, address, length):
    with pytest.raises(ToolError):
        service.dispatch("read", {"address": address, "length": length}, context)


def test_ram_write_and_read_base64_roundtrip(service, context):
    commit(service, context, kind="write", address=0x20000001, data="00 12 FE FF")
    result = service.dispatch("read", {"address": 0x20000001, "length": 4}, context)
    assert base64.b64decode(result["data"]) == b"\x00\x12\xfe\xff"


def test_new_preview_invalidates_previous_token(service, context):
    first = service.prepare({"kind": "erase_all"})
    service.prepare({"kind": "write", "address": 0, "data": "AA"})
    with pytest.raises(ToolError, match="失效"):
        service.execute(first["token"], context)


def test_disconnect_invalidates_prepared_plan(service, context):
    plan = service.prepare({"kind": "erase_all"})
    service.dispatch("disconnect", {}, context)
    service.dispatch("connect", {"probe_id": "DEMO-CMSIS-DAP-001"}, context)
    with pytest.raises(ToolError, match="失效"):
        service.execute(plan["token"], context)


def test_cancel_before_write_preserves_data_and_consumes_token(service):
    plan = service.prepare({"kind": "write", "address": 0, "data": "AA"})
    cancel = Event()
    cancel.set()
    with pytest.raises(Cancelled):
        service.execute(plan["token"], OperationContext(cancel))
    assert service.backend.read(0, 1) == b"\xff"


def test_cancel_during_ram_write_halts_and_stops_at_chunk_boundary(service):
    cancel = Event()
    plan = service.prepare({"kind": "write", "address": 0x20000000, "data": "AA " * 8192})
    ctx = OperationContext(cancel, lambda event: cancel.set() if event.get("phase") == "写入 RAM" else None)
    with pytest.raises(Cancelled):
        service.execute(plan["token"], ctx)
    assert service.backend.read(0x20000000, 4096) == b"\xaa" * 4096
    assert service.backend.read(0x20001000, 4096) == bytes(4096)
    assert service.backend.state == "HALTED"


def test_verify_mismatch_reports_address(service, context, tmp_path):
    path = tmp_path / "firmware.bin"
    path.write_bytes(b"\xff\xaa")
    with pytest.raises(ToolError, match="0x00000001"):
        service.dispatch("verify", {"path": str(path), "base_address": 0}, context)


def test_reset_failure_is_reported_separately_from_successful_program(service, context, monkeypatch):
    def fail(*args):
        raise OSError("reset transfer failed")

    monkeypatch.setattr(service.backend, "control", fail)
    result = commit(service, context, kind="write", address=0, data="AA BB", run_after=True)
    assert result["verified"] and result["warning"]
    assert "未确认" in result["message"]


def test_read_preserves_running_state(service, context):
    assert service.backend.state == "RUNNING"
    service.dispatch("read", {"address": 0, "length": 16}, context)
    assert service.backend.state == "RUNNING"


def test_flash_download_rejects_ram_segment(service, tmp_path):
    path = tmp_path / "bad.bin"
    path.write_bytes(b"1234")
    with pytest.raises(ToolError, match="RAM"):
        service.prepare({"kind": "program", "path": str(path), "base_address": 0x20000000})


def test_configuration_region_is_refused_with_a_clear_reason(service, tmp_path):
    from intelhex import IntelHex

    image = IntelHex()
    image.puts(0x0, b"\x01\x02\x03\x04")
    image.puts(0x00FFD000, b"\xff\xff\xff\xfe")  # e.g. an APPROTECT word left in a merged image
    path = tmp_path / "with-uicr.hex"
    image.write_hex_file(str(path))
    with pytest.raises(ToolError, match="配置区 UICR"):
        service.prepare({"kind": "program", "path": str(path)})
    with pytest.raises(ToolError, match="配置区 UICR"):
        service.prepare({"kind": "write", "address": 0x00FFD000, "data": "00 00 00 00"})
