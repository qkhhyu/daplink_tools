"""flow_run in the worker (docs/flow-api.md#测试与验收): the example flows on the demo target and UART."""

from __future__ import annotations

import copy
import json
import threading
import time
from pathlib import Path

import pytest
from test_rtt_worker import Worker

from daplink_tools.backends.demo import DemoBackend
from daplink_tools.core.fault import load_snapshot
from daplink_tools.core.models import Cancelled, OperationContext, ToolError
from daplink_tools.core.service import OperationService
from daplink_tools.serialport.manager import SerialManager

ROOT = Path(__file__).resolve().parents[1]
EXAMPLE = json.loads((ROOT / "examples" / "flow-api.json").read_text(encoding="utf-8"))
FLOWS = EXAMPLE["flows"]


class Bench:
    """The worker's service with the demo target and its simulated UART, in this process."""

    def __init__(self, probe_id: str = "DEMO-CMSIS-DAP-001", probe_type: str = "cmsisdap"):
        self.events: list[dict] = []
        self.backend = DemoBackend()
        self.service = OperationService(self.backend, self.events.append)
        self.service.serial = SerialManager(self.events.append, simulated=self.backend.uart)
        self.call("connect", {"probe_id": probe_id, "probe_type": probe_type, "connect_mode": "attach"})

    def call(self, command: str, params: dict | None = None, ctx: OperationContext | None = None) -> dict:
        return self.service.dispatch(command, params or {}, ctx or OperationContext())

    def run(self, flow: dict, report_dir: Path, ctx: OperationContext | None = None, **params) -> dict:
        request = {"flow": flow, "base_dir": str(ROOT), "report_dir": str(report_dir), **params}
        return self.call("flow_run", request, ctx)

    def close(self) -> None:
        self.service.shutdown()
        self.service.serial.shutdown()
        self.backend.disconnect()


@pytest.fixture
def bench():
    bench = Bench()
    yield bench
    bench.close()


def flow(name: str, **changes) -> dict:
    result = copy.deepcopy(FLOWS[name])
    result.update(changes)
    return result


def test_the_boot_check_passes_and_writes_its_report_and_logs(bench, tmp_path):
    steps = []
    report = bench.run(flow("boot_check"), tmp_path, OperationContext(emit=steps.append))
    assert report["result"] == "passed" and report["reason"] is None
    assert [step["status"] for step in report["steps"]] == ["passed"] * 8
    saved = json.loads(Path(report["files"]["report"]).read_text(encoding="utf-8"))
    assert saved == report
    rtt, uart = report["sources"]["rtt"], report["sources"]["uart"]
    assert rtt["started_by_flow"] and rtt["address"] == 0x20010000
    assert uart == {
        **uart,
        "opened_by_flow": True,
        "port": "SIM-UART0",
        "port_from": "probe",
        "device": EXAMPLE["flow_run"]["report_passed"]["sources"]["uart"]["device"],
    }
    logs = [Path(path) for path in report["files"]["logs"]]
    assert [path.name.split("-")[0] for path in logs] == ["rtt", "serial"]
    assert all(path.parent == tmp_path and path.suffix == ".log" for path in logs)
    assert "RTT ready" in logs[0].read_text(encoding="utf-8")
    assert "selftest: 3 passed, 0 failed" in logs[1].read_text(encoding="utf-8")
    assert not list(tmp_path.glob("*.jsonl"))  # Text logs only.
    assert report["environment"]["probe"] == EXAMPLE["flow_run"]["report_passed"]["environment"]["probe"]
    # What the flow opened is closed again.
    assert bench.call("rtt_status")["enabled"] is False
    assert bench.service.serial.status({"port": "SIM-UART0"})["state"] == "closed"
    running = [(step["index"], step["status"]) for step in steps if step["event"] == "flow_step"]
    assert running[:2] == [(0, "running"), (0, "passed")] and len(running) == 16
    assert any(step["event"] == "progress" for step in steps)  # Programming reports progress as usual.


def test_a_failed_selftest_saves_a_snapshot_the_diagnostics_page_opens(bench, tmp_path):
    report = bench.run(flow("selftest_fail"), tmp_path)
    expected = EXAMPLE["expected"]["selftest_fail"]
    assert (report["result"], report["reason"]["code"], report["reason"]["step"]) == (
        expected["result"],
        expected["code"],
        expected["step"],
    )
    snapshot = report["snapshot"]
    assert snapshot["error"] is None and snapshot["kept_halted"] is False
    assert snapshot["path"].endswith(".snapshot.json") and Path(snapshot["path"]).parent == tmp_path
    assert load_snapshot(snapshot["path"])["format"] == "daplink-tools/core-snapshot"
    assert bench.backend.state == "RUNNING"  # Read, then resumed.


def test_a_capture_and_a_port_already_open_are_used_as_they_are(bench, tmp_path):
    bench.service.serial.dispatch("serial_open", {"port": "SIM-UART0", "baudrate": 921600})
    bench.call("rtt_start", {"address": "0x20010000"})
    report = bench.run(flow("boot_check"), tmp_path)
    assert report["result"] == "passed"
    rtt, uart = report["sources"]["rtt"], report["sources"]["uart"]
    assert not rtt["started_by_flow"] and not uart["opened_by_flow"]
    assert uart["config"]["baudrate"] == 921600 and report["files"]["logs"] == []
    assert bench.call("rtt_status")["enabled"] is True  # Still capturing, still open.
    assert bench.service.serial.status({"port": "SIM-UART0"})["state"] == "open"


def test_a_port_the_flow_uses_cannot_be_closed_meanwhile(bench, tmp_path):
    slow = flow("boot_check")
    slow["steps"] = [{"type": "observe", "source": "uart", "duration_ms": 1500, "fail": [{"contains": "x"}]}]
    steps, result = [], {}
    ctx = OperationContext(emit=steps.append)
    thread = threading.Thread(target=lambda: result.update(bench.run(slow, tmp_path, ctx)))
    thread.start()
    deadline = time.monotonic() + 5
    while not any(step.get("status") == "running" for step in steps) and time.monotonic() < deadline:
        time.sleep(0.01)
    with pytest.raises(ToolError) as caught:
        bench.service.serial.dispatch("serial_close", {"port": "SIM-UART0"})
    assert caught.value.code == "SERIAL_IN_USE"
    thread.join(10)
    assert result["result"] == "passed"


@pytest.mark.parametrize(
    ("source", "ports", "message"),
    [
        ({"kind": "serial", "port": "COM99"}, None, "COM99"),
        ({"kind": "serial", "port": "probe"}, {"uart": "COM42"}, "COM42"),
    ],
)
def test_a_serial_source_that_cannot_open_ends_the_run(bench, tmp_path, source, ports, message):
    broken = flow("boot_check", sources={"uart": source})
    broken["steps"] = [{"type": "wait", "source": "uart", "match": {"contains": "x"}, "timeout_ms": 100}]
    report = bench.run(broken, tmp_path, **({"ports": ports} if ports else {}))
    assert report["result"] == "error" and report["reason"]["code"] == "FLOW_SOURCE_UNAVAILABLE"
    assert message in report["reason"]["message"] and report["steps"][0]["status"] == "skipped"


def test_probe_port_refuses_a_serial_number_shared_between_probe_types(bench, tmp_path):
    serial = bench.backend.config.probe_id
    bench.service.serial.set_probes(
        [{"probe_type": kind, "serial_number": serial} for kind in ("cmsisdap", "jlink")]
    )
    assert bench.service.serial.ports()["ports"][0]["probe"] is None
    check = flow(
        "boot_check",
        sources={"uart": {"kind": "serial", "port": "probe"}},
        steps=[{"type": "delay", "ms": 0}],
    )
    report = bench.run(check, tmp_path)
    assert report["reason"]["code"] == "FLOW_SOURCE_UNAVAILABLE"
    assert not bench.backend.uart.opened
    assert bench.run(check, tmp_path, ports={"uart": "SIM-UART0"})["result"] == "passed"


def test_two_sources_on_one_port_release_the_flow_owned_session(bench, tmp_path):
    aliases = {"a": {"kind": "serial", "port": "probe"}, "b": {"kind": "serial", "port": "SIM-UART0"}}
    check = flow("boot_check", sources=aliases, steps=[{"type": "delay", "ms": 0}])
    report = bench.run(check, tmp_path)
    assert report["result"] == "passed"
    assert not bench.backend.uart.opened
    assert bench.service.serial.status({"port": "SIM-UART0"})["state"] == "closed"


def test_the_probe_port_needs_the_connected_probe(tmp_path):
    bench = Bench(probe_id="801000001", probe_type="jlink")  # The demo UART belongs to the CMSIS-DAP probe.
    try:
        broken = flow("boot_check", sources={"uart": {"kind": "serial", "port": "probe"}})
        broken["steps"] = [{"type": "delay", "ms": 0}]
        report = bench.run(broken, tmp_path)
        assert report["reason"]["code"] == "FLOW_SOURCE_UNAVAILABLE"
        assert "801000001" in report["reason"]["message"] and "没有找到" in report["reason"]["message"]
    finally:
        bench.close()


def test_rtt_that_is_never_found_is_an_unavailable_source(bench, tmp_path):
    lost = flow("match_timeout")
    lost["sources"] = {"rtt": {"kind": "rtt", "address": "0x20030000", "search_timeout_ms": 1000}}
    lost["steps"] = [{"type": "wait", "source": "rtt", "match": {"contains": "x"}, "timeout_ms": 5000}]
    report = bench.run(lost, tmp_path)
    assert report["result"] == "error" and report["reason"]["code"] == "FLOW_SOURCE_UNAVAILABLE"
    assert "未找到有效 RTT 控制块" in report["reason"]["message"]


@pytest.mark.parametrize(
    ("failure", "code"),
    [
        (ToolError("reset failed", code="RESET_FAILED"), "FLOW_STEP_ERROR"),
        (ConnectionError("No ACK"), "FLOW_TRANSPORT_ERROR"),
    ],
)
def test_program_reset_failure_never_passes(bench, tmp_path, monkeypatch, failure, code):
    image = tmp_path / "firmware.bin"
    image.write_bytes(b"\xaa\xbb")
    step = {"type": "program", "files": [{"path": str(image), "base_address": 0}], "reset_before": False}
    original = bench.backend.control

    def control(action, reset_type):
        if action == "reset":
            raise failure
        return original(action, reset_type)

    monkeypatch.setattr(bench.backend, "control", control)
    report = bench.run(flow("boot_check", sources={}, steps=[step], on_failure={"snapshot": False}), tmp_path)
    assert report["result"] == "error" and report["reason"]["code"] == code
    assert report["steps"][0]["detail"]["error"]["message"] == str(failure)
    assert bench.backend.connected == (code != "FLOW_TRANSPORT_ERROR")


def test_transport_error_while_reading_environment_stops_before_steps(bench, tmp_path, monkeypatch):
    def lost():
        raise ConnectionError("No ACK")

    monkeypatch.setattr(bench.backend, "info", lost)
    report = bench.run(flow("boot_check", sources={}, steps=[{"type": "reset"}]), tmp_path)
    assert report["reason"]["code"] == "FLOW_TRANSPORT_ERROR"
    assert report["steps"][0]["status"] == "skipped" and not bench.backend.connected


def test_background_transport_loss_stops_flow(bench, tmp_path, monkeypatch):
    def lose_probe():
        raise ConnectionError("No ACK")

    monkeypatch.setattr(bench.backend, "rtt_tick", lose_probe)
    report = bench.run(flow("match_timeout", steps=[{"type": "delay", "ms": 50}]), tmp_path)
    assert report["result"] == "error" and report["reason"]["code"] == "FLOW_TRANSPORT_ERROR"
    assert report["snapshot"] is None and not bench.backend.connected


def test_a_missing_image_is_a_step_error(bench, tmp_path):
    broken = flow("boot_check")
    broken["steps"] = [{"type": "program", "files": [{"path": "no/such/firmware.hex"}]}]
    report = bench.run(broken, tmp_path)
    assert report["result"] == "error" and report["reason"]["code"] == "FLOW_STEP_ERROR"
    assert report["steps"][0]["detail"]["error"]["message"]


def test_cancelling_a_wait_cancels_the_run(bench, tmp_path):
    waiting = flow("match_timeout")
    waiting["steps"] = [
        {"type": "wait", "source": "rtt", "match": {"contains": "never"}, "timeout_ms": 60000}
    ]
    ctx = OperationContext()
    threading.Timer(0.5, ctx.cancel.set).start()
    started = time.monotonic()
    report = bench.run(waiting, tmp_path, ctx)
    assert report["result"] == "cancelled" and time.monotonic() - started < 3
    assert report["steps"][0]["status"] == "cancelled" and report["snapshot"] is None
    with pytest.raises(Cancelled):
        ctx.check_cancel()


def test_requests_that_cannot_start_are_errors(bench, tmp_path):
    with pytest.raises(ToolError) as caught:
        bench.run({"format": "daplink-tools/flow", "version": 1}, tmp_path)
    assert caught.value.code == "FLOW_INVALID"
    blocker = tmp_path / "file"
    blocker.write_text("x", encoding="utf-8")
    with pytest.raises(ToolError) as caught:
        bench.run(flow("match_timeout"), blocker / "reports")
    assert caught.value.code == "FLOW_REPORT_FAILED"
    with pytest.raises(ToolError, match="base_dir"):
        bench.call(
            "flow_run", {"flow": flow("match_timeout"), "base_dir": "relative", "report_dir": str(tmp_path)}
        )
    with pytest.raises(ToolError, match="不是流程的串口来源"):
        bench.run(flow("match_timeout"), tmp_path, ports={"rtt": "COM1"})
    bench.call("gdb_start", {"port": 0})
    with pytest.raises(ToolError) as caught:
        bench.run(flow("match_timeout"), tmp_path)
    assert caught.value.code == "TARGET_OWNED_BY_GDB"
    bench.call("gdb_stop")


# --- through the worker process ------------------------------------------------------------------------


def test_the_worker_runs_a_flow_while_serial_commands_are_answered(tmp_path):
    worker = Worker()
    try:
        worker.request("connect", {"probe_id": "DEMO-CMSIS-DAP-001", "connect_mode": "attach"})
        worker.counter += 1
        task = str(worker.counter)
        request = {"flow": FLOWS["boot_check"], "base_dir": str(ROOT), "report_dir": str(tmp_path)}
        worker.process.stdin.write(json.dumps({"id": task, "command": "flow_run", "params": request}) + "\n")
        worker.process.stdin.flush()
        first = worker.wait(lambda event: event["event"] == "flow_step")
        assert first["id"] == task and first["status"] == "running"
        # The serial lane answers while the target thread runs the flow.
        status = worker.request("serial_status", {"port": "SIM-UART0"})
        assert status["port"] == "SIM-UART0"
        done = worker.wait(
            lambda event: event.get("id") == task and event["event"] in {"result", "error"}, 30
        )
        assert done["event"] == "result" and done["result"]["result"] == "passed" and done["connected"]
        steps = [event for event in worker.events if event["event"] == "flow_step"]
        assert len(steps) == 16 and all(event["id"] == task for event in steps)
        assert any(event["event"] == "serial_data" for event in worker.events)  # The terminal sees it too.
    finally:
        worker.close()
