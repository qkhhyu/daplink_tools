"""Serial ports without hardware (docs/serial-api.md#测试与验收): loop://, stand-in ports, the demo UART."""

import base64
import io
import json
import threading
import time
from pathlib import Path

import pytest

from daplink_tools.backends.demo import DemoBackend
from daplink_tools.backends.demo_uart import PORT as SIM_PORT
from daplink_tools.core.events import EventWriter
from daplink_tools.core.models import ToolError
from daplink_tools.serialport.config import SerialConfig
from daplink_tools.serialport.manager import SerialManager
from daplink_tools.serialport.ports import match_probe, natural_key, open_error, port_entry
from daplink_tools.serialport.session import safe_name
from daplink_tools.serialport.textlog import SerialTextLog, format_serial_header


class Events:
    def __init__(self):
        self.items, self.lock = [], threading.RLock()  # Predicates read the events again.

    def __call__(self, event):
        with self.lock:
            self.items.append(json.loads(json.dumps(event)))

    def of(self, kind):
        with self.lock:
            return [event for event in self.items if event["event"] == kind]

    def text(self, direction="rx"):
        return "".join(event["text"] for event in self.of("serial_data") if event["direction"] == direction)

    def wait(self, predicate, timeout=5.0):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            with self.lock:
                found = [event for event in self.items if predicate(event)]
            if found:
                return found[-1]
            time.sleep(0.01)
        raise AssertionError("event missing")


class FakePort:
    """A port whose reads return the queued chunks; ``fail`` makes the next read or write raise."""

    def __init__(self):
        self.chunks, self.written, self.lock = [], [], threading.Lock()
        self.fail = None
        self.timeout_after = None  # Number of writes that succeed before a write timeout.
        self.is_open = True
        self.config = None
        self.cts = self.dsr = True
        self.ri = self.cd = False

    def apply_config(self, config):
        self.config = config

    def read(self, size):
        if not self.is_open:
            raise OSError("closed")
        if self.fail:
            raise self.fail
        with self.lock:
            if self.chunks:
                return self.chunks.pop(0)
        time.sleep(0.005)
        return b""

    def write(self, data):
        if self.fail:
            raise self.fail
        if self.timeout_after is not None and len(self.written) >= self.timeout_after:
            raise type("SerialTimeoutException", (OSError,), {})("Write timeout")
        self.written.append(bytes(data))
        return len(data)

    def feed(self, *chunks):
        with self.lock:
            self.chunks.extend(chunks)

    def close(self):
        self.is_open = False


class Ports:
    """A port list and opener for the manager: COM5 (USB) until ``unplug``."""

    def __init__(self):
        self.present = True
        self.serial = "SN-1"
        self.opened: list[FakePort] = []
        self.refuse = None

    def list(self):
        if not self.present:
            return []
        entry = {"port": "COM5", "description": "USB 串行设备", "manufacturer": "Microsoft", "kind": "usb"}
        return [entry | {"vid": 0x0D28, "pid": 0x0204, "serial_number": self.serial, "location": "1-4:x.1"}]

    def open(self, name, config):
        if self.refuse:
            raise self.refuse
        port = FakePort()
        port.apply_config(config)
        self.opened.append(port)
        return port


@pytest.fixture
def fake(tmp_path):
    events, ports = Events(), Ports()
    manager = SerialManager(events, lister=ports.list, opener=ports.open)
    yield manager, events, ports
    manager.shutdown()


# --- settings and port list -----------------------------------------------------------------------


def test_config_defaults_types_and_live_changes():
    config = SerialConfig.from_dict({})
    assert (config.baudrate, config.bytesize, config.parity, config.stopbits) == (115200, 8, "none", 1)
    assert config.line() == "115200 8N1" and config.record_min_free_bytes == 512 * 1024 * 1024
    assert SerialConfig.from_dict({"stopbits": 1.5, "bytesize": 5, "parity": "even"}).line() == "115200 5E1.5"
    assert SerialConfig.from_dict({"flow_control": "rtscts"}).line() == "115200 8N1 · RTS/CTS"
    assert SerialConfig.from_dict({"encoding": "GBK"}).encoding == "gbk"
    for bad in (
        {"baudrate": True},
        {"baudrate": 49},
        {"bytesize": 9},
        {"stopbits": True},
        {"parity": "x"},
        {"dtr": 1},
        {"newline": "cr"},
        {"write_timeout_ms": 50},
        {"encoding": "base64"},
        {"unknown": 1},
        {"record_text": False, "record_raw": False},
    ):
        with pytest.raises(ToolError):
            SerialConfig.from_dict(bad)
    changed = config.changed({"baudrate": 921600, "newline": "any"})
    assert changed.baudrate == 921600 and changed.newline == "any" and changed.record_dir == ""
    with pytest.raises(ToolError, match="记录设置"):
        config.changed({"record_dir": "x"})


def test_port_entries_sort_naturally_and_match_probes_by_whole_serial():
    class Info:
        def __init__(self, device, description, vid=None, serial=None):
            self.device, self.description, self.vid, self.pid = (
                device,
                description,
                vid,
                0x0204 if vid else None,
            )
            self.serial_number, self.manufacturer, self.location = serial, "Microsoft", None

    entry = port_entry(Info("COM25", "USB 串行设备 (COM25)", 0x0D28, "LCKFB-1"))
    assert entry["description"] == "USB 串行设备" and entry["kind"] == "usb"
    assert port_entry(Info("COM7", "com0com - serial port emulator (COM7)"))["kind"] == "other"
    assert sorted(["COM25", "COM3", "COM10", "SIM-UART0"], key=natural_key) == [
        "COM3",
        "COM10",
        "COM25",
        "SIM-UART0",
    ]
    probes = [{"probe_type": "cmsisdap", "serial_number": "LCKFB-1"}]
    assert match_probe("LCKFB-1", probes) == {"probe_type": "cmsisdap", "probe_id": "LCKFB-1"}
    assert match_probe("LCKFB", probes) is None and match_probe("lckfb-1", probes) is None
    assert match_probe(None, probes) is None
    assert match_probe("LCKFB-1", [{**probes[0], "instance_count": 2}]) is None
    assert match_probe("LCKFB-1", [*probes, {**probes[0], "probe_type": "jlink"}]) is None


def test_open_errors_are_classified_from_pyserial_messages():
    config = SerialConfig()

    def code(message, present=True, kind=Exception):
        return open_error("COM9", config, kind(message), present).code

    missing = "could not open port 'COM9': FileNotFoundError(2, '系统找不到指定的文件。', None, 2)"
    busy = "could not open port 'COM9': PermissionError(13, '拒绝访问。', None, 5)"
    rejected = (
        "Cannot configure port, something went wrong. Original message: OSError(22, '参数错误。', None, 87)"
    )
    assert code(missing) == "SERIAL_PORT_NOT_FOUND"
    assert code(busy) == "SERIAL_PORT_BUSY"
    assert code(rejected) == "SERIAL_CONFIG_REJECTED"
    assert code("Invalid baud rate", kind=ValueError) == "SERIAL_CONFIG_REJECTED"
    assert code("OSError(22, '连到系统上的设备没有发挥作用。', None, 31)") == "SERIAL_IO_ERROR"
    assert code("something", present=False) == "SERIAL_PORT_NOT_FOUND"
    error = open_error("COM9", SerialConfig(bytesize=8, stopbits=1.5), Exception(rejected), True)
    assert error.details == {"port": "COM9", "field": "stopbits"}
    assert safe_name("SIM-UART0") == "SIM-UART0" and safe_name("loop://") == "loop___"


def test_text_log_columns_newline_modes_and_header():
    log = SerialTextLog("any")
    base = {"event": "serial_data", "received_at": "2026-12-22T02:15:03.120+00:00"}
    lines = log.feed({**base, "direction": "rx", "text": "a\rb\r"}, 0) + log.feed(
        {**base, "direction": "rx", "text": "\nc\r\n"}, 0
    )
    assert [line.text for line in lines] == ["a", "b", "c"]
    assert lines[0].format().endswith("       a\n")  # Two spaces, then the empty five-character column.
    sent = log.feed({**base, "direction": "tx", "text": "status\r\n"}, 0)
    assert sent[0].format().endswith("     › status\n")
    lf = SerialTextLog("lf")
    assert [line.text for line in lf.feed({**base, "direction": "rx", "text": "x\ry\r\n"}, 0)] == ["xy"]
    note = lf.feed(
        {
            "event": "serial_state",
            "time": "2026-12-22T02:15:06.500+00:00",
            "state": "disconnected",
            "reason": "unplugged",
            "port": "COM25",
            "config": {"auto_reopen": True},
        },
        0,
    )
    assert note[0].format().endswith("   ·   端口已断开：COM25，等待重新打开\n")
    header = format_serial_header(
        {
            "port": "COM25",
            "stream_id": "5b0e",
            "volume": 2,
            "started_at": "2026-12-22T02:15:03.101+00:00",
            "config": SerialConfig(newline="any").to_dict(),
            "device": {"description": "USB 串行设备", "vid": 0x0D28, "pid": 0x0204, "serial_number": "SN"},
        }
    )
    assert "（第 2 卷）" in header and "COM25 · USB 串行设备 · USB 0D28:0204 · 序列号 SN" in header
    assert "115200 8N1" in header and "分行：CR、LF、CRLF" in header
    assert all(line.startswith("#") for line in header.splitlines())


# --- sessions -------------------------------------------------------------------------------------


def test_loop_port_sends_receives_decodes_and_changes_settings(tmp_path):
    events = Events()
    manager = SerialManager(events, lister=lambda: [])
    try:
        snapshot = manager.dispatch("serial_open", {"port": "loop://", "record_dir": str(tmp_path)})
        assert (
            snapshot["state"] == "open"
            and snapshot["generation"] == 1
            and snapshot["device"]["kind"] == "other"
        )
        result = manager.dispatch("serial_send", {"port": "loop://", "text": "温度=25\r\n"})
        assert result == {
            "port": "loop://",
            "written": 11,
            "requested": 11,
            "complete": True,
            "remaining_b64": "",
            "uncertain_bytes": 0,
        }
        events.wait(lambda event: "温度=25" in events.text())
        manager.dispatch("serial_set", {"port": "loop://", "baudrate": 921600, "encoding": "gbk"})
        assert events.of("serial_state")[-1]["reason"] == "settings"
        manager.dispatch(
            "serial_send", {"port": "loop://", "data_b64": base64.b64encode("中".encode("gbk")).decode()}
        )
        events.wait(lambda event: events.text().endswith("中"))
        sequences = [event["sequence"] for event in events.of("serial_data")]
        assert sequences == sorted(sequences) and len(set(sequences)) == len(sequences)
        with pytest.raises(ToolError) as error:
            manager.dispatch("serial_send", {"port": "loop://", "text": "a", "data_b64": "YQ=="})
        with pytest.raises(ToolError):
            manager.dispatch("serial_send", {"port": "loop://", "data_b64": "not base64!"})
        manager.dispatch("serial_close", {"port": "loop://"})
        with pytest.raises(ToolError) as error:
            manager.dispatch("serial_send", {"port": "loop://", "text": "a"})
        assert error.value.code == "SERIAL_NOT_OPEN" and error.value.details["state"] == "closed"
    finally:
        manager.shutdown()
    log = next(tmp_path.glob("serial-loop___-*.log")).read_text(encoding="utf-8")
    assert "     › 温度=25" in log and "       温度=25" in log and "设置已修改：921600 8N1" in log


def test_split_multibyte_characters_are_decoded_across_reads(fake):
    manager, events, ports = fake
    manager.dispatch("serial_open", {"port": "COM5"})
    data = "[INF] boot\r\n温度=25\r\n".encode()
    ports.opened[0].feed(data[:14], data[14:])
    events.wait(lambda event: events.text() == "[INF] boot\r\n温度=25\r\n")
    texts = [event["text"] for event in events.of("serial_data")]
    assert texts == ["[INF] boot\r\n", "温度=25\r\n"]  # The first read ends inside "温".


def test_limits_duplicates_and_closing_twice(fake):
    manager, events, ports = fake
    manager.dispatch("serial_open", {"port": "COM5"})
    with pytest.raises(ToolError) as error:
        manager.dispatch("serial_open", {"port": "COM5"})
    assert error.value.code == "SERIAL_ALREADY_OPEN"
    for name in ("COM6", "COM7", "COM8"):
        manager.dispatch("serial_open", {"port": name})
    with pytest.raises(ToolError) as error:
        manager.dispatch("serial_open", {"port": "COM9"})
    assert error.value.code == "SERIAL_LIMIT" and error.value.details == {"limit": 4}
    assert manager.dispatch("serial_close", {"port": "COM6"})["state"] == "closed"
    assert manager.dispatch("serial_close", {"port": "COM6"})["state"] == "closed"
    assert manager.dispatch("serial_close", {"port": "COM42"})["state"] == "closed"
    manager.dispatch("serial_open", {"port": "COM9"})
    ports_listed = manager.dispatch("serial_ports", {})["ports"]
    assert [entry["port"] for entry in ports_listed] == ["COM5"] and ports_listed[0]["open"] is True
    status = manager.dispatch("serial_status", {})["ports"]
    assert [entry["port"] for entry in status] == ["COM5", "COM6", "COM7", "COM8", "COM9"]


def test_unplug_and_reopen_keeps_stream_and_files(fake, tmp_path):
    manager, events, ports = fake
    opened = manager.dispatch("serial_open", {"port": "COM5", "record_dir": str(tmp_path)})
    ports.opened[0].feed(b"before\n")
    events.wait(lambda event: "before" in events.text())
    ports.present = False
    ports.opened[0].fail = OSError("ClearCommError failed")
    lost = events.wait(lambda event: event["event"] == "serial_state" and event["state"] == "disconnected")
    assert lost["reason"] == "unplugged" and lost["error"] == "端口已消失：COM5，等待重新打开"
    ports.serial = "SN-OTHER"
    ports.present = True
    other = events.wait(lambda event: event["event"] == "serial_state" and "序列号不同" in event["error"])
    assert other["state"] == "disconnected"
    ports.serial = "SN-1"
    back = events.wait(lambda event: event["event"] == "serial_state" and event["reason"] == "reopened")
    assert back["state"] == "open" and back["generation"] == 2
    assert back["stream_id"] == opened["stream_id"] and back["record_files"] == opened["record_files"]
    ports.opened[-1].feed(b"after\n")
    events.wait(lambda event: "after" in events.text())
    manager.dispatch("serial_close", {"port": "COM5"})
    log = Path(opened["record_files"][0]).read_text(encoding="utf-8")
    assert "端口已断开：COM5，等待重新打开" in log and "已重新打开 COM5（第 2 次打开）" in log
    assert log.index("before") < log.index("after")


def test_without_auto_reopen_a_lost_port_stays_disconnected(fake):
    manager, events, ports = fake
    manager.dispatch("serial_open", {"port": "COM5", "auto_reopen": False})
    ports.opened[0].fail = OSError("device not functioning")
    lost = events.wait(lambda event: event["event"] == "serial_state" and event["state"] == "disconnected")
    assert lost["reason"] == "io_error" and "未开启自动重新打开" in lost["error"]
    time.sleep(1.3)
    assert (
        len(ports.opened) == 1
        and manager.dispatch("serial_status", {"port": "COM5"})["state"] == "disconnected"
    )


def test_reopen_refused_by_another_program_is_reported_once(fake):
    manager, events, ports = fake
    manager.dispatch("serial_open", {"port": "COM5"})
    ports.refuse = ToolError("COM5 被其它程序占用或拒绝访问", code="SERIAL_PORT_BUSY")
    ports.opened[0].fail = OSError("gone")
    events.wait(lambda event: event["event"] == "serial_state" and "重新打开失败" in event.get("error", ""))
    time.sleep(1.2)
    refused = [event for event in events.of("serial_state") if "重新打开失败" in event["error"]]
    assert len(refused) == 1
    ports.refuse = None
    events.wait(lambda event: event["event"] == "serial_state" and event["reason"] == "reopened")


def test_send_in_chunks_reports_a_write_timeout_and_io_errors(fake):
    manager, events, ports = fake
    manager.dispatch("serial_open", {"port": "COM5", "flow_control": "rtscts"})
    port = ports.opened[0]
    port.timeout_after = 1
    data = bytes(range(256)) * 12  # 3072 bytes: the second 1024-byte chunk times out.
    result = manager.dispatch("serial_send", {"port": "COM5", "data_b64": base64.b64encode(data).decode()})
    assert result["written"] == 1024 and result["requested"] == 3072 and not result["complete"]
    assert result["uncertain_bytes"] == 1024 and base64.b64decode(result["remaining_b64"]) == data[1024:]
    assert port.written == [data[:1024]]
    port.timeout_after = None
    port.fail = OSError("gone")
    with pytest.raises(ToolError) as error:
        manager.dispatch("serial_send", {"port": "COM5", "text": "x"})
    assert error.value.code == "SERIAL_IO_ERROR"
    assert manager.dispatch("serial_status", {"port": "COM5"})["state"] == "disconnected"
    with pytest.raises(ToolError) as error:
        manager.dispatch("serial_send", {"port": "COM5", "text": "x"})
    assert error.value.code == "SERIAL_NOT_OPEN"


def test_records_follow_the_rtt_rules(fake, tmp_path):
    manager, events, ports = fake
    opened = manager.dispatch(
        "serial_open",
        {"port": "COM5", "record_dir": str(tmp_path), "record_keep": False, "record_max_bytes": 1024},
    )
    assert all(name.endswith(".part") for name in opened["record_files"])
    assert Path(opened["record_files"][0]).name.startswith("serial-COM5-")
    ports.opened[0].feed(*[f"line {index:04d} ".encode() * 8 + b"\n" for index in range(40)])
    events.wait(lambda event: "line 0039" in events.text())
    manager.dispatch("serial_send", {"port": "COM5", "text": "status\r\n"})
    manager.dispatch("serial_close", {"port": "COM5"})
    closed = manager.dispatch("serial_status", {"port": "COM5"})
    assert closed["state"] == "closed" and closed["recording"] is False and len(closed["record_files"]) > 2
    kept = manager.dispatch("serial_record", {"port": "COM5", "keep": True})
    assert kept["record_keep"] and not any(name.endswith(".part") for name in kept["record_files"])
    raw = [
        json.loads(line) for line in Path(kept["record_files"][1]).read_text(encoding="utf-8").splitlines()
    ]
    header = raw[0]
    assert header["event"] == "serial_record_header" and header["version"] == 1 and header["port"] == "COM5"
    assert header["device"]["serial_number"] == "SN-1" and header["config"]["record_keep"] is False
    tx = [
        event
        for path in kept["record_files"]
        if path.endswith(".jsonl")
        for event in map(json.loads, Path(path).read_text(encoding="utf-8").splitlines())
        if event.get("direction") == "tx"
    ]
    assert tx and "sequence" not in tx[0] and tx[0]["text"] == "status\r\n"
    assert list(tmp_path.glob("*.lock"))  # As with RTT: the closed record stays protected until reopened.
    # Not kept: the next opening of the same port removes them; kept files stay.
    manager.dispatch("serial_record", {"port": "COM5", "keep": False})
    reopened = manager.dispatch("serial_open", {"port": "COM5", "record_dir": str(tmp_path)})
    assert all(not Path(path).exists() for path in kept["record_files"])
    manager.shutdown()
    assert not list(tmp_path.glob("*.lock")) and all(Path(path).exists() for path in reopened["record_files"])


def test_flow_use_blocks_close_until_released(fake):
    manager, events, ports = fake
    session, opened = manager.use("COM5", {"baudrate": 9600})
    assert opened and session.config.baudrate == 9600
    with pytest.raises(ToolError) as error:
        manager.dispatch("serial_close", {"port": "COM5"})
    assert error.value.code == "SERIAL_IN_USE"
    again, opened_again = manager.use("COM5")
    assert again is session and not opened_again
    manager.release(again, close=False)
    manager.release(session, close=True)
    assert session.state == "closed"


# --- the demo UART and the output queue -----------------------------------------------------------


def test_demo_uart_boots_after_reset_and_answers_lines():
    backend = DemoBackend()
    events = Events()
    manager = SerialManager(events, simulated=backend.uart)
    try:
        listed = manager.dispatch("serial_ports", {})["ports"]
        assert [entry["port"] for entry in listed] == [SIM_PORT] and listed[0]["kind"] == "simulated"
        with pytest.raises(ToolError) as error:
            manager.dispatch("serial_open", {"port": "COM3"})
        assert error.value.code == "SERIAL_PORT_NOT_FOUND"
        manager.dispatch("serial_open", {"port": SIM_PORT})
        backend.control("reset_halt", "default")
        manager.dispatch("serial_send", {"port": SIM_PORT, "text": "ping\r\n\r\nselftest fail\n"})
        time.sleep(0.2)
        assert events.text() == ""  # Halted: nothing printed, lines wait in the receive buffer.
        backend.control("resume", "default")
        events.wait(lambda event: "selftest: 2 passed, 1 failed" in events.text())
        assert events.text() == "[UART] Demo boot 2\r\npong\r\nselftest: 2 passed, 1 failed\r\n"
        backend.control("reset", "default")
        manager.dispatch("serial_send", {"port": SIM_PORT, "text": "hello\r"})
        events.wait(lambda event: "echo: hello" in events.text())
        assert events.text().endswith("[UART] Demo boot 3\r\necho: hello\r\n")
    finally:
        manager.shutdown()


def test_output_queue_bounds_serial_data_separately_from_rtt():
    gate, entered = threading.Event(), threading.Event()

    class BlockedStream(io.StringIO):
        def write(self, value):
            entered.set()
            assert gate.wait(5)
            return super().write(value)

    stream = BlockedStream()
    writer = EventWriter(stream, max_data_events=2)
    writer.emit({"event": "ready"})
    assert entered.wait(2)
    for sequence in range(10):
        writer.emit(
            {
                "event": "serial_data",
                "port": "COM5",
                "stream_id": "s",
                "sequence": sequence,
                "data_b64": "eHg=",
            }
        )
    writer.emit({"event": "rtt_data", "stream_id": "r", "sequence": 1, "data_b64": "eA=="})
    writer.emit({"event": "result", "id": "1", "command": "serial_send", "result": {}})
    gate.set()
    writer.close()
    events = [json.loads(line) for line in stream.getvalue().splitlines()]
    assert sum(event["event"] == "serial_data" for event in events) == 2
    assert sum(event["event"] == "rtt_data" for event in events) == 1
    gap = next(event for event in events if event["event"] == "serial_gap")
    assert gap == {
        "event": "serial_gap",
        "port": "COM5",
        "stream_id": "s",
        "reason": "consumer_slow",
        "dropped_events": 8,
        "dropped_bytes": 16,
    }
    assert not any(event["event"] == "rtt_gap" for event in events)
    assert any(event["event"] == "result" for event in events)
