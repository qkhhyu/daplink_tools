import base64
import json
import struct
from pathlib import Path
from threading import Event

import pytest

from daplink_tools.backends.demo import DemoBackend
from daplink_tools.core.models import Cancelled, ConnectionConfig, OperationContext, ToolError
from daplink_tools.core.service import OperationService
from daplink_tools.rtt.config import RttConfig
from daplink_tools.rtt.recording import RotatingCapture


class Clock:
    def __init__(self):
        self.now = 0.0

    def __call__(self):
        return self.now

    def advance(self, seconds=0.1):
        self.now += seconds


@pytest.fixture
def capture():
    backend = DemoBackend()
    backend.connect(ConnectionConfig(probe_id="DEMO-CMSIS-DAP-001"))
    events, clock = [], Clock()
    service = OperationService(backend, events.append)
    service.rtt.clock = clock
    yield service, events, clock
    service.rtt.shutdown()


def drive(service, clock, count=30):
    for _ in range(count):
        clock.advance()
        service.rtt.poll()


def received(events):
    return b"".join(base64.b64decode(e["data_b64"]) for e in events if e["event"] == "rtt_data")


def test_scan_receives_boot_and_down_channel_echo_without_halting(capture, monkeypatch):
    service, events, clock = capture
    monkeypatch.setattr(service.backend, "halt", lambda: pytest.fail("RTT must not halt a running target"))
    service.dispatch("rtt_start", {}, OperationContext())
    drive(service, clock)
    assert service.rtt.state == "running"
    assert service.rtt.address == 0x20010000
    assert b"RTT ready" in received(events)
    reply = service.dispatch("rtt_send", {"text": "hello\n"}, OperationContext())
    assert reply["complete"] and reply["written"] == 6
    drive(service, clock)
    assert b"[ECHO] hello\n" in received(events)
    assert service.backend.state == "RUNNING"


def test_split_utf8_and_partial_lines_are_decoded_without_losing_raw_bytes(capture):
    service, events, clock = capture
    service.rtt.start({"address": 0x20010000, "up_channels": [0]})
    drive(service, clock, 2)
    events.clear()
    raw = "中文日志".encode("utf-8")
    service.backend._rtt_push(0, raw[:2])
    drive(service, clock, 1)
    assert received(events) == raw[:2]
    assert [e["text"] for e in events if e["event"] == "rtt_data"] == [""]
    service.backend._rtt_push(0, raw[2:])
    drive(service, clock, 1)
    assert received(events) == raw
    assert "".join(e["text"] for e in events if e["event"] == "rtt_data") == "中文日志"


def test_pause_resume_and_programming_preserve_the_user_pause_choice(capture):
    service, events, clock = capture
    context = OperationContext()
    service.rtt.start({"address": 0x20010000})
    drive(service, clock, 2)
    generation = service.rtt.generation
    plan = service.prepare({"kind": "write", "address": 0, "data": "AA BB", "run_after": True})
    service.dispatch("execute", {"token": plan["token"]}, context)
    assert service.rtt.state == "searching"
    drive(service, clock, 2)
    assert service.rtt.generation > generation
    assert b"Demo boot 2" in received(events)
    service.dispatch("rtt_pause", {}, context)
    plan = service.prepare({"kind": "write", "address": 0, "data": "CC"})
    service.dispatch("execute", {"token": plan["token"]}, context)
    assert service.rtt.state == "paused" and service.rtt.reason == "user"


def test_failed_or_cancelled_program_does_not_automatically_resume_rtt(capture):
    service, _, clock = capture
    service.rtt.start({"address": 0x20010000})
    drive(service, clock, 2)
    plan = service.prepare({"kind": "write", "address": 0, "data": "AA BB"})
    cancelled = Event()
    cancelled.set()
    with pytest.raises(Cancelled):
        service.dispatch("execute", {"token": plan["token"]}, OperationContext(cancelled))
    assert service.rtt.state == "paused" and service.rtt.reason == "operation_failed"


def test_reset_control_forces_relocation_and_fresh_channel_generation(capture):
    service, events, clock = capture
    service.rtt.start({"address": 0x20010000})
    drive(service, clock, 2)
    generation = service.rtt.generation
    service.dispatch("control", {"action": "reset"}, OperationContext())
    drive(service, clock, 2)
    assert service.rtt.generation == generation + 1
    assert b"Demo boot 2" in received(events)


def test_corrupt_control_block_retries_search_and_recovers(capture):
    service, _, clock = capture
    service.rtt.start({"address": 0x20010000})
    drive(service, clock, 2)
    service.backend.write_ram(0x20010000, bytes(24))
    drive(service, clock, 1)
    assert service.rtt.state == "searching"
    service.backend._init_rtt()
    drive(service, clock, 8)
    assert service.rtt.state == "running"


def test_reconnect_keeps_the_exact_probe_and_uses_attach_without_cpu_resume(capture, monkeypatch):
    service, events, clock = capture
    service.rtt.start({"address": 0x20010000})
    drive(service, clock, 2)
    original = service.backend.connect
    configs = []

    def connect(config):
        configs.append(config)
        return original(config)

    monkeypatch.setattr(service.backend, "connect", connect)
    service.backend.disconnect()
    drive(service, clock, 15)
    assert service.rtt.state == "running"
    assert [config.probe_id for config in configs] == ["DEMO-CMSIS-DAP-001"]
    assert configs[0].connect_mode == "attach"
    service.dispatch("disconnect", {}, OperationContext())
    drive(service, clock, 20)
    assert service.rtt.state == "stopped"
    assert len(configs) == 1  # Explicit disconnection never reconnects.


def test_reconnect_reopens_the_same_jlink_and_waits_while_it_is_gone(monkeypatch):
    backend = DemoBackend()
    backend.connect(ConnectionConfig(probe_id="801000001", probe_type="jlink", connect_mode="halt"))
    events, clock = [], Clock()
    service = OperationService(backend, events.append)
    service.rtt.clock = clock
    try:
        service.rtt.start({"address": 0x20010000})
        drive(service, clock, 2)
        original, present = backend.connect, backend._found
        configs = []

        def connect(config):
            configs.append(config)
            return original(config)

        monkeypatch.setattr(backend, "connect", connect)
        monkeypatch.setattr(backend, "_found", lambda kind: [] if kind == "jlink" else present(kind))
        backend.disconnect()  # The J-Link is unplugged; the CMSIS-DAP is still there.
        drive(service, clock, 25)
        assert service.rtt.state == "disconnected" and service.rtt.reason == "waiting_for_same_probe"
        assert len(configs) >= 2 and not backend.connected
        assert {(c.backend, c.probe_type, c.probe_id, c.connect_mode) for c in configs} == {
            ("pyocd", "jlink", "801000001", "attach")
        }
        monkeypatch.setattr(backend, "_found", present)  # Plugged back in.
        drive(service, clock, 15)
        assert service.rtt.state == "running"
        assert (backend.config.probe_type, backend.config.probe_id) == ("jlink", "801000001")
    finally:
        service.rtt.shutdown()


def test_transport_fault_emits_connection_loss_then_recovers_the_same_session(capture, monkeypatch):
    service, events, clock = capture
    service.rtt.start({"address": 0x20010000})
    drive(service, clock, 2)
    original = service.backend.read

    def fail_once(*args):
        monkeypatch.setattr(service.backend, "read", original)
        raise OSError("probe unplugged")

    monkeypatch.setattr(service.backend, "read", fail_once)
    drive(service, clock, 1)
    assert service.rtt.state == "disconnected" and not service.backend.connected
    assert any(event["event"] == "rtt_connection" and not event["connected"] for event in events)
    drive(service, clock, 20)
    assert service.rtt.state == "running" and service.backend.connected
    assert service.rtt.connection.probe_id == "DEMO-CMSIS-DAP-001"


def test_disabling_reconnect_does_not_open_any_probe_after_transport_loss(capture, monkeypatch):
    service, _, clock = capture
    service.rtt.start({"address": 0x20010000, "auto_reconnect": False})
    drive(service, clock, 2)
    service.backend.disconnect()
    monkeypatch.setattr(service.backend, "connect", lambda *args: pytest.fail("reconnect disabled"))
    drive(service, clock, 30)
    assert not service.backend.connected


def test_search_timeout_invalid_channels_and_readiness_errors_are_explicit(capture):
    service, _, clock = capture
    service.backend.write_ram(0x20010000, bytes(24))
    service.rtt.start({"address": 0x20010000, "search_timeout_ms": 1000})
    drive(service, clock, 15)
    assert service.rtt.state == "error" and service.rtt.reason == "search_timeout"
    with pytest.raises(ToolError):
        service.rtt.send({"text": "hello"})
    service.rtt.stop()
    service.backend._init_rtt()
    service.rtt.start({"address": 0x20010000, "up_channels": [15]})
    drive(service, clock, 1)
    assert service.rtt.state == "error"


@pytest.mark.parametrize(
    "params",
    [
        {"address": "0x40000000"},
        {"address": "0x20010001"},
        {"poll_interval_ms": 1},
        {"scan_start": "0x20000000"},
        {"up_channels": []},
        {"encoding": "hex_codec"},
        {"auto_reconnect": "true"},
        {"unknown": True},
    ],
)
def test_invalid_configuration_is_rejected_without_starting(capture, params):
    service, _, _ = capture
    with pytest.raises(ToolError):
        service.rtt.start(params)
    assert not service.rtt.enabled


def test_bad_base64_and_inactive_down_channel_report_partial_send(capture):
    service, _, clock = capture
    service.rtt.start({"address": 0x20010000})
    drive(service, clock, 2)
    with pytest.raises(ToolError):
        service.rtt.send({"data_b64": "!!!"})
    with pytest.raises(ToolError):
        service.rtt.send({"text": "hi", "data_b64": "AA=="})
    result = service.rtt.send({"data_b64": base64.b64encode(b"x" * 5000).decode()})
    assert result["written"] == 4095 and not result["complete"]
    assert len(base64.b64decode(result["remaining_b64"])) == 905


def test_capture_is_rotated_and_preexisting_files_are_never_removed(tmp_path):
    unrelated = tmp_path / "user.log"
    unrelated.write_text("keep")
    capture = RotatingCapture(str(tmp_path), "test", 1024, 2, text=False)
    for index in range(20):
        capture.write({"sequence": index, "text": "x" * 450})
    capture.close()
    capture.release()
    files = sorted(tmp_path.glob("rtt-*.jsonl"))
    assert len(files) == 2
    assert unrelated.read_text() == "keep"
    records = [json.loads(line) for file in files for line in file.read_text(encoding="utf-8").splitlines()]
    assert records[-1]["sequence"] == 19
    assert all(file.stat().st_size <= 1024 for file in files)


def test_recording_keeps_raw_and_text_with_channel_and_host_timestamp(capture, tmp_path):
    service, _, clock = capture
    service.rtt.start({"address": 0x20010000, "record_dir": str(tmp_path)})
    drive(service, clock, 2)
    files = [Path(path) for path in service.rtt.status()["record_files"]]
    assert len(files) == 2
    stopped = service.rtt.stop()
    assert stopped["record_files"] == [str(path) for path in files]
    raw = next(path for path in files if path.suffix == ".jsonl")
    records = [json.loads(line) for line in raw.read_text(encoding="utf-8").splitlines()]
    assert records[0]["event"] == "rtt_record_header" and records[0]["version"] == 2
    data = next(record for record in records if record["event"] == "rtt_data")
    assert base64.b64decode(data["data_b64"]).startswith(b"[INF]")
    assert data["channel"] == 0 and data["received_at"].endswith("+00:00")


def test_elf_symbol_lookup_uses_a_defined_32_bit_symbol(tmp_path):
    # ELF32 containing an actual string table and symbol table; no mocked ELF parser.
    path = tmp_path / "app.elf"
    strings = b"\0_SEGGER_RTT\0"
    symbols = bytes(16) + struct.pack("<IIIBBH", 1, 0x20010000, 96, 0x11, 0, 0xFFF1)
    sym_offset = 52 + len(strings)
    sh_offset = sym_offset + len(symbols)
    header = b"\x7fELF\x01\x01\x01" + bytes(9)
    header += struct.pack("<HHIIIIIHHHHHH", 2, 40, 1, 0, 0, sh_offset, 0, 52, 0, 0, 40, 3, 0)
    sections = bytes(40)
    sections += struct.pack("<10I", 0, 3, 0, 0, 52, len(strings), 0, 0, 1, 0)
    sections += struct.pack("<10I", 0, 2, 0, 0, sym_offset, len(symbols), 1, 1, 4, 16)
    path.write_bytes(header + strings + symbols + sections)
    assert RttConfig(elf=str(path)).symbol_address() == 0x20010000


def test_record_write_and_close_errors_do_not_disconnect_the_target(capture, tmp_path, monkeypatch):
    service, events, clock = capture
    service.rtt.start({"address": 0x20010000, "record_dir": str(tmp_path)})

    original_close = service.rtt._record.close

    def disk_failure(*args, **kwargs):
        raise OSError("disk unavailable")

    def close_failure(*args, **kwargs):
        original_close(*args, **kwargs)
        raise OSError("disk unavailable")

    monkeypatch.setattr(service.rtt._record, "write", disk_failure)
    monkeypatch.setattr(service.rtt._record, "close", close_failure)
    drive(service, clock, 2)
    assert service.rtt.state == "running" and service.backend.connected
    assert not service.rtt.status()["recording"]
    assert any(event["event"] == "rtt_warning" for event in events)
    assert b"RTT ready" in received(events)


def test_invalid_text_stream_preserves_raw_capture_without_reconnecting(capture):
    service, events, clock = capture
    service.rtt.start({"address": 0x20010000, "encoding": "utf-16"})
    drive(service, clock, 2)
    assert service.rtt.state == "error"
    assert service.backend.connected
    assert b"RTT ready" in received(events)


def test_internal_read_bug_is_not_mislabeled_as_probe_loss(capture, monkeypatch):
    service, events, clock = capture
    service.rtt.start({"address": 0x20010000})
    drive(service, clock, 2)
    monkeypatch.setattr(service.backend, "rtt_tick", lambda: None)

    def bad_read(*args):
        raise TypeError("reader bug")

    monkeypatch.setattr(service.backend, "read", bad_read)
    drive(service, clock, 1)
    status = service.rtt.status()
    assert status["state"] == "error" and status["reason"] == "internal_error"
    assert service.backend.connected
    assert status["last_fault"]["category"] == "internal"
    assert status["last_fault"]["memory_access"] == {"operation": "read", "address": 0x20010000, "length": 24}
    assert "TypeError: reader bug" in status["last_fault"]["traceback"]
    assert not any(e["event"] == "rtt_connection" and not e["connected"] for e in events)


def test_automatic_reconnect_invalidates_a_prepared_write(capture):
    service, _, clock = capture
    service.rtt.start({"address": 0x20010000})
    drive(service, clock, 2)
    plan = service.prepare({"kind": "write", "address": 0, "data": "A5"})
    service.backend.disconnect()
    drive(service, clock, 20)
    assert service.backend.connected and service.rtt.state == "running"
    with pytest.raises(ToolError, match="失效"):
        service.execute(plan["token"], OperationContext())
    assert service.backend.read(0, 1) == b"\xff"


def test_real_pyocd_transfer_error_records_diagnostic_and_reconnects(capture, monkeypatch):
    from pyocd.core.exceptions import TransferError

    from daplink_tools.backends.pyocd_backend import PyOcdBackend

    service, _, clock = capture
    service.rtt.start({"address": 0x20010000})
    drive(service, clock, 2)
    monkeypatch.setattr(service.backend, "rtt_tick", lambda: None)
    original = service.backend.read

    def fail_once(*args):
        monkeypatch.setattr(service.backend, "read", original)
        raise TransferError("No ACK")

    monkeypatch.setattr(service.backend, "is_transport_error", PyOcdBackend.is_transport_error)
    monkeypatch.setattr(service.backend, "read", fail_once)
    drive(service, clock, 1)
    fault = service.rtt.status()["last_fault"]
    assert fault["category"] == "transport" and fault["exception_type"].endswith("TransferError")
    assert fault["phase"] == "validate_control_block" and fault["frequency"] == 10_000_000
    assert fault["memory_access"]["operation"] == "read"
    assert not service.backend.connected
    drive(service, clock, 20)
    assert service.backend.connected and service.rtt.state == "running"
    assert service.rtt.status()["last_fault"] == fault  # Keep evidence after recovery.


def test_consumer_pointer_write_failure_is_identified_and_not_blindly_retried(capture, monkeypatch):
    service, _, clock = capture
    service.rtt.start({"address": 0x20010000})
    drive(service, clock, 2)
    monkeypatch.setattr(service.backend, "rtt_tick", lambda: None)
    service.backend._rtt_push(0, b"pending\n")
    writes = []

    def fail_write(address, data):
        writes.append((address, data))
        raise OSError("ACK lost during pointer commit")

    monkeypatch.setattr(service.backend, "write_ram", fail_write)
    drive(service, clock, 1)
    fault = service.rtt.status()["last_fault"]
    assert fault["memory_access"] == {"operation": "write", "address": 0x20010000 + 24 + 16, "length": 4}
    assert fault["phase"] == "read_up_channel_0" and fault["category"] == "transport"
    assert len(writes) == 1 and service.rtt.state == "disconnected"


def test_internal_bug_during_reconnect_stops_retry_loop(capture, monkeypatch):
    service, _, clock = capture
    service.rtt.start({"address": 0x20010000})
    drive(service, clock, 2)
    service.backend.disconnect()
    calls = []

    def bad_connect(*args):
        calls.append(args)
        raise RuntimeError("connect bug")

    monkeypatch.setattr(service.backend, "connect", bad_connect)
    drive(service, clock, 30)
    assert service.rtt.state == "error" and service.rtt.reason == "internal_error"
    assert service.rtt.status()["last_fault"]["phase"] == "reconnect"
    assert len(calls) == 1
