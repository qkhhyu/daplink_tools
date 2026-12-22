import base64
import io
import json
import queue
import subprocess
import sys
import threading
import time

import pytest

from daplink_tools.core.events import EventWriter


class Worker:
    def __init__(self, scenario: str = "mixed", extra: tuple[str, ...] = ()):
        self.process = subprocess.Popen(
            [
                sys.executable,
                "-m",
                "daplink_tools",
                "--worker",
                "--demo",
                "--demo-scenario",
                scenario,
                *extra,
            ],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            encoding="utf-8",
            bufsize=1,
        )
        self.queue = queue.Queue()
        self.events = []
        self.counter = 0
        self.reader = threading.Thread(target=self._read, daemon=True)
        self.reader.start()
        self.wait(lambda event: event["event"] == "ready")

    def _read(self):
        for line in self.process.stdout:
            self.queue.put(json.loads(line))

    def wait(self, predicate, timeout=8):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            event = self.queue.get(timeout=max(0.01, deadline - time.monotonic()))
            self.events.append(event)
            if predicate(event):
                return event
        raise TimeoutError("worker event missing")

    def request(self, command, params=None, error=False):
        self.counter += 1
        task_id = str(self.counter)
        self.process.stdin.write(
            json.dumps({"id": task_id, "command": command, "params": params or {}}) + "\n"
        )
        self.process.stdin.flush()
        event = self.wait(lambda event: event.get("id") == task_id and event["event"] in {"result", "error"})
        assert event["event"] == ("error" if error else "result"), event
        return event if error else event["result"]

    def close(self):
        if self.process.poll() is None:
            self.process.stdin.write(json.dumps({"id": "shutdown", "command": "shutdown"}) + "\n")
            self.process.stdin.flush()
            try:
                self.process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.process.kill()  # This helper always starts the demo backend.
                self.process.wait(timeout=2)
        self.reader.join(1)
        self.process.stdin.close()
        self.process.stdout.close()


@pytest.fixture
def worker():
    worker = Worker()
    yield worker
    worker.close()


def test_worker_streams_without_an_active_request_and_handles_unicode_down_channel(worker, tmp_path):
    worker.request("connect", {"probe_id": "DEMO-CMSIS-DAP-001"})
    worker.request("rtt_start", {"address": "0x20010000", "record_dir": str(tmp_path)})
    first = worker.wait(lambda event: event["event"] == "rtt_data")
    assert "RTT ready" in first["text"]
    assert "id" not in first
    result = worker.request("rtt_send", {"text": "中文测试\n"})
    assert result["complete"]
    echo = worker.wait(lambda event: event["event"] == "rtt_data" and "[ECHO]" in event["text"])
    assert "中文测试" in echo["text"]
    assert base64.b64decode(echo["data_b64"]) == "[ECHO] 中文测试\n".encode()
    assert worker.request("info")["target"].startswith("nRF54")
    assert worker.request("rtt_status")["enabled"]


def test_worker_pauses_for_program_and_rediscovers_rtt_after_reset(worker):
    worker.request("connect", {"probe_id": "DEMO-CMSIS-DAP-001"})
    worker.request("rtt_start", {"address": "0x20010000"})
    worker.wait(lambda event: event["event"] == "rtt_data")
    plan = worker.request(
        "prepare", {"kind": "write", "address": 0, "data": "01 02 03 04", "run_after": True}
    )
    assert worker.request("execute", {"token": plan["token"]})["verified"]
    boot = worker.wait(lambda event: event["event"] == "rtt_data" and "Demo boot 2" in event["text"])
    assert boot["generation"] >= 2
    assert any(event["event"] == "rtt_state" and event["reason"] == "operation" for event in worker.events)
    worker.request("disconnect")
    assert worker.request("rtt_status")["state"] == "stopped"


def test_failed_foreground_operation_keeps_capture_paused_until_explicit_resume(worker):
    worker.request("connect", {"probe_id": "DEMO-CMSIS-DAP-001"})
    worker.request("rtt_start", {"address": "0x20010000"})
    worker.wait(lambda event: event["event"] == "rtt_data")
    worker.request("execute", {"token": "invalid"}, error=True)
    status = worker.request("rtt_status")
    assert status["state"] == "paused" and status["reason"] == "operation_failed"
    worker.request("rtt_resume")
    worker.wait(lambda event: event["event"] == "rtt_state" and event["state"] == "running")
    worker.request("rtt_pause")
    worker.request("rtt_send", {"text": "not allowed"}, error=True)
    assert worker.request("rtt_status")["reason"] == "user"


def test_slow_consumer_has_bounded_data_queue_and_never_loses_command_results():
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
    for sequence in range(100):
        writer.emit({"event": "rtt_data", "stream_id": "test", "sequence": sequence, "data_b64": "eA=="})
    writer.emit({"event": "result", "id": "1", "result": {"ok": True}})
    assert writer._data_count["rtt_data"] == 2
    gate.set()
    writer.close()
    events = [json.loads(line) for line in stream.getvalue().splitlines()]
    assert sum(event["event"] == "rtt_data" for event in events) == 2
    gap = next(event for event in events if event["event"] == "rtt_gap")
    assert gap["dropped_events"] == 98 and gap["dropped_bytes"] == 98
    assert any(event["event"] == "result" and event["id"] == "1" for event in events)


def test_cli_demo_can_receive_send_and_record_without_qt(tmp_path):
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "daplink_tools.rtt.cli",
            "--demo",
            "--duration",
            "0.5",
            "--address",
            "0x20010000",
            "--send",
            "hello",
            "--record-dir",
            str(tmp_path),
        ],
        capture_output=True,
        encoding="utf-8",
        timeout=10,
    )
    assert result.returncode == 0, result.stderr
    assert "RTT ready" in result.stdout and "[ECHO] hello" in result.stdout
    assert list(tmp_path.glob("rtt-*.jsonl"))
    assert "[ECHO] hello" in next(tmp_path.glob("rtt-*.log")).read_text(encoding="utf-8")
    assert not list(tmp_path.glob("*.lock"))


def test_worker_can_save_stopped_recording_without_target_connection(worker, tmp_path):
    worker.request("connect", {"probe_id": "DEMO-CMSIS-DAP-001"})
    worker.request("rtt_start", {"address": "0x20010000", "record_dir": str(tmp_path), "record_keep": False})
    worker.wait(lambda event: event["event"] == "rtt_data")
    worker.request("disconnect")
    status = worker.request("rtt_record", {"keep": True})
    assert not status["connected"] and not status["recording"]
    assert all(not name.endswith(".part") for name in status["record_files"])
    assert "RTT ready" in next(tmp_path.glob("*.log")).read_text(encoding="utf-8")
    worker.close()
    assert len(list(tmp_path.glob("*.log"))) == 1


def test_worker_shutdown_removes_unkept_files(worker, tmp_path):
    worker.request("connect", {"probe_id": "DEMO-CMSIS-DAP-001"})
    status = worker.request("rtt_start", {"record_dir": str(tmp_path), "record_keep": False})
    assert status["record_files"] and all(name.endswith(".part") for name in status["record_files"])
    worker.close()
    assert not list(tmp_path.iterdir())


def test_qt_worker_client_routes_stream_events_while_finite_requests_still_work(qtbot):
    from daplink_tools.ui.client import WorkerClient

    client = WorkerClient(demo=True)
    events, results = [], []
    client.rtt_event.connect(events.append)
    client.result.connect(lambda command, result: results.append((command, result)))
    client.start()
    try:
        qtbot.waitUntil(lambda: client.ready, timeout=10000)
        assert client.submit("connect", {"probe_id": "DEMO-CMSIS-DAP-001"})
        qtbot.waitUntil(lambda: not client.busy, timeout=10000)
        assert client.submit("rtt_start", {"address": "0x20010000"})
        qtbot.waitUntil(
            lambda: not client.busy and any(event["event"] == "rtt_data" for event in events), timeout=10000
        )
        assert client.submit("info")
        qtbot.waitUntil(lambda: not client.busy, timeout=10000)
        assert results[-1][0] == "info"
    finally:
        qtbot.waitUntil(lambda: not client.busy, timeout=10000)
        assert client.shutdown()
