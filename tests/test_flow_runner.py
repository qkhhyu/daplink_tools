"""FlowRunner on a simulated target and clock (docs/flow-api.md#测试与验收): the example's runs and failures."""

import copy
import heapq
import itertools
import json
import os
from datetime import datetime, timezone
from pathlib import Path

import pytest

from daplink_tools.core.errors import Cancelled, ToolError
from daplink_tools.flow.report import report_name, snapshot_name
from daplink_tools.flow.runner import Chunk, FlowRunner
from daplink_tools.flow.schema import FORMAT, VERSION

ROOT = Path(__file__).resolve().parents[1]
EXAMPLE = json.loads((ROOT / "examples" / "flow-api.json").read_text(encoding="utf-8"))
FLOWS = EXAMPLE["flows"]
RUN = EXAMPLE["flow_run"]
PASSED, FAILED = RUN["report_passed"], RUN["report_failed"]
RUN_ID = PASSED["run_id"]
STARTED = datetime(2026, 12, 22, 2, 15, 0, 214000, tzinfo=timezone.utc)
SAMPLE = os.path.normpath(ROOT / "examples" / "sample-firmware" / "sample.elf")
SHA256 = PASSED["steps"][0]["detail"]["files"][0]["sha256"]


class TransportError(Exception):
    pass


class SimulatedTarget:
    """The example's demo target on a millisecond clock: boot output, RTT echo and self-test replies.

    Durations: opening sources 35 ms, programming 612 ms, reset 20 ms, sending 2 ms (serial) or 1 ms (RTT),
    snapshot and closing 38 ms each. Like a real host, poll() returns early when a cancel is requested.
    """

    def __init__(self):
        self.start = self.now = 50_000
        self.queue = []
        self.order = itertools.count()
        self.calls = []
        self.polls = []
        self.program_ms = 612
        self.cancel_at = None
        self.open_error = None
        self.program_error = None
        self.poll_error = None  # (from this clock time, exception)
        self.snapshot_error = None
        self.source_errors = {}

    def at(self, ms: int) -> int:
        return self.start + ms

    def later(self, delay: int, source: str, channel, text: str):
        heapq.heappush(self.queue, (self.now + delay, next(self.order), source, channel, text))

    def monotonic(self):
        return self.now / 1000

    def check_cancel(self):
        if self.cancel_at is not None and self.now >= self.cancel_at:
            raise Cancelled("已取消")

    def is_transport_error(self, error):
        return isinstance(error, TransportError)

    def environment(self):
        return copy.deepcopy(PASSED["environment"])

    def open_sources(self, sources, record_dir):
        self.calls.append(("open_sources", copy.deepcopy(sources), record_dir))
        self.now += 35
        if self.open_error is not None:
            raise self.open_error
        return {name: copy.deepcopy(PASSED["sources"][name]) for name in sources if name in PASSED["sources"]}

    def close_sources(self):
        self.calls.append(("close_sources",))
        self.now += 38

    def poll(self, timeout):
        self.polls.append(timeout)
        if self.poll_error is not None and self.now >= self.poll_error[0]:
            raise self.poll_error[1]
        limit = self.now + round(timeout * 1000)
        if self.cancel_at is not None and self.now < self.cancel_at < limit:
            limit = self.cancel_at
        if not self.queue or self.queue[0][0] > limit:
            self.now = limit
            return []
        self.now = max(self.now, self.queue[0][0])
        chunks = []
        while self.queue and self.queue[0][0] <= self.now:
            time, _, source, channel, text = heapq.heappop(self.queue)
            chunks.append(Chunk(source, channel, text, time / 1000))
        return chunks

    def source_error(self, source):
        return self.source_errors.get(source)

    def program(self, images, preserve, reset_before, run_after):
        self.calls.append(("program", images, preserve, reset_before, run_after))
        if self.program_error is not None:
            raise self.program_error
        self.now += self.program_ms
        self._boot()
        return {
            "files": [{"size": 14132, "sha256": SHA256}],
            "bytes": 236,
            "verified": True,
            "state": "RUNNING",
        }

    def reset(self, halt):
        self.calls.append(("reset", halt))
        self.now += 20
        self._boot()
        return {"reset_type": "default", "state": "HALTED" if halt else "RUNNING"}

    def send(self, source, channel, data):
        self.calls.append(("send", source, channel, data))
        self.now += 2 if source == "uart" else 1
        text = data.decode()
        if source == "uart":
            failed = 1 if "fail" in text else 0
            self.later(23 + failed, "uart", None, f"selftest: {3 - failed} passed, {failed} failed\r\n")
        else:
            self.later(38, "rtt", channel, f"[ECHO] {text.strip()}\n")
        return {"bytes": len(data), "complete": True}

    def snapshot(self, keep_halted, path):
        self.calls.append(("snapshot", keep_halted, path))
        self.now += 38
        if self.snapshot_error is not None:
            raise self.snapshot_error
        return {"path": path, "error": None, "kept_halted": keep_halted}

    def _boot(self):
        self.later(5, "uart", None, "[UART] Demo boot 3\r\n")
        self.later(41, "rtt", 0, "[INF] Demo boot 3; RTT ready\n")
        for second in range(5):
            self.later(1042 + 1000 * second, "rtt", 1, "[DBG] heartbeat\n")


def run(flow, tmp_path, target=None, **options):
    target = target or SimulatedTarget()
    events = []
    runner = FlowRunner(
        flow,
        target,
        base_dir=str(ROOT),
        report_dir=str(tmp_path / "reports"),
        emit=events.append,
        run_id=RUN_ID,
        started_at=STARTED,
        **options,
    )
    return runner.run(), events, target


def folder(tmp_path) -> Path:
    return (tmp_path / "reports").resolve()


def name() -> str:
    return report_name(STARTED.astimezone(), RUN_ID)


def outcome(report) -> tuple:
    reason = report["reason"] or {}
    return report["result"], reason.get("code"), reason.get("step")


def statuses(report) -> list:
    return [step["status"] for step in report["steps"]]


def flow_of(steps, sources=None, **fields) -> dict:
    flow = {
        "format": FORMAT,
        "version": VERSION,
        "name": "测试流程",
        "sources": sources or {},
        "steps": steps,
    }
    flow.update(fields)
    return flow


@pytest.mark.parametrize("flow", sorted(EXAMPLE["expected"]))
def test_example_outcomes(flow, tmp_path):
    expected = EXAMPLE["expected"][flow]
    report, _, _ = run(FLOWS[flow], tmp_path)
    assert outcome(report) == (expected["result"], expected.get("code"), expected.get("step"))


def test_boot_check_reproduces_the_passed_report(tmp_path):
    report, _, target = run(FLOWS["boot_check"], tmp_path)
    expected = copy.deepcopy(PASSED)
    expected["steps"][0]["detail"]["files"][0]["resolved"] = SAMPLE
    expected["files"]["report"] = str(folder(tmp_path) / name())
    assert report == expected
    written = json.loads((folder(tmp_path) / name()).read_text(encoding="utf-8"))
    assert written == report
    opened = target.calls[0]
    assert opened[1]["rtt"]["search_timeout_ms"] == 10000 and opened[1]["uart"]["port"] == "probe"
    assert opened[2] == str(folder(tmp_path))
    assert target.calls[1] == ("program", [{"path": SAMPLE}], True, True, True)
    assert ("send", "uart", None, b"selftest\r\n") in target.calls and (
        "send",
        "rtt",
        0,
        b"ping\n",
    ) in target.calls
    assert target.calls[-1] == ("close_sources",)
    assert 0 <= min(target.polls) and max(target.polls) <= 0.05


def test_events_match_the_example(tmp_path):
    report, events, _ = run(FLOWS["boot_check"], tmp_path)
    expected = [
        {key: value for key, value in event.items() if key != "id"}
        for event in RUN["events"]
        if event["event"] == "flow_step"
    ]
    expected[1]["detail"]["files"][0]["resolved"] = SAMPLE
    assert events[:4] == expected
    assert [(event["index"], event["status"]) for event in events] == [
        (index, status) for index in range(8) for status in ("running", "passed")
    ]
    for event, step in zip(events[1::2], report["steps"]):
        assert event == {"event": "flow_step", "run_id": RUN_ID, **step}
    events[1]["detail"]["bytes"] = 0  # Events are copies.
    assert report["steps"][0]["detail"]["bytes"] == 236


def test_selftest_failure_reproduces_the_failed_report(tmp_path):
    report, events, target = run(FLOWS["selftest_fail"], tmp_path)
    expected = copy.deepcopy(FAILED)
    expected["steps"][0]["detail"]["files"][0]["resolved"] = SAMPLE
    expected["steps"][4]["detail"]["failed_by"]["source"] = (
        "uart"  # Flow-level fails can come from any source.
    )
    expected["files"]["report"] = str(folder(tmp_path) / name())
    snapshot = str(folder(tmp_path) / snapshot_name(name()))
    expected["snapshot"]["path"] = snapshot
    assert report == expected
    assert Path(snapshot).name == name()[: -len(".json")] + ".snapshot.json"
    assert target.calls[-2:] == [("snapshot", False, snapshot), ("close_sources",)]
    assert [(event["index"], event["status"]) for event in events[-5:]] == [
        (4, "running"),
        (4, "failed"),
        (5, "skipped"),
        (6, "skipped"),
        (7, "skipped"),
    ]
    assert events[-1] == {
        "event": "flow_step",
        "run_id": RUN_ID,
        "index": 7,
        "type": "observe",
        "label": "观察 RTT 1.5 秒",
        "status": "skipped",
    }


def test_match_timeout(tmp_path):
    report, _, target = run(FLOWS["match_timeout"], tmp_path)
    assert report["reason"]["message"] == "等待超时：1 秒内没有匹配“never printed”的行"
    reset, wait = report["steps"]
    assert reset["detail"] == {"reset_type": "default", "state": "RUNNING"} and target.calls[1] == (
        "reset",
        False,
    )
    assert (wait["status"], wait["started_ms"], wait["duration_ms"]) == ("failed", 55, 1000)
    boot = {"t_ms": 96, "channel": 0, "text": "[INF] Demo boot 3; RTT ready", "partial": False}
    assert wait["detail"] == {
        "source": "rtt",
        "channel": 0,
        "condition": {"contains": "never printed"},
        "timeout_ms": 1000,
        "last_lines": {"rtt": [boot]},
    }
    assert report["transcript"] == [{"source": "rtt", **boot}]  # The serial output has no source here.
    assert report["snapshot"] is None and all(call[0] != "snapshot" for call in target.calls)
    assert report["files"]["logs"] == PASSED["sources"]["rtt"]["record_files"]


def test_total_timeout_during_a_step(tmp_path):
    report, _, _ = run(dict(FLOWS["boot_check"], timeout_ms=1000), tmp_path)
    assert outcome(report) == ("failed", "FLOW_TOTAL_TIMEOUT", 7)
    assert report["reason"]["message"] == "超出流程总时长 1 秒"
    observe = report["steps"][7]
    assert observe["started_ms"] + observe["duration_ms"] == 1000
    assert observe["detail"]["lines"] == 0 and set(observe["detail"]["last_lines"]) == {"rtt", "uart"}
    assert report["snapshot"]["path"].endswith(".snapshot.json")


def test_total_timeout_before_a_step(tmp_path):
    target = SimulatedTarget()
    target.program_ms = 1500  # A running program step is not interrupted.
    report, _, _ = run(dict(FLOWS["boot_check"], timeout_ms=1000), tmp_path, target)
    assert outcome(report) == ("failed", "FLOW_TOTAL_TIMEOUT", 1)
    assert statuses(report)[:2] == ["passed", "failed"] and report["steps"][1]["duration_ms"] == 0


def test_final_program_must_finish_within_total_timeout(tmp_path):
    target = SimulatedTarget()
    target.program_ms = 1500
    step = {"type": "program", "files": [{"path": "app.hex"}]}
    report, _, _ = run(flow_of([step], timeout_ms=1000), tmp_path, target)
    assert outcome(report) == ("failed", "FLOW_TOTAL_TIMEOUT", 0)
    assert report["steps"][0]["detail"]["verified"] is True


def test_incomplete_send_stops_following_steps(tmp_path):
    target = SimulatedTarget()
    target.send = lambda *_: {"bytes": 1, "complete": False}
    steps = [{"type": "send", "source": "rtt", "text": "go"}, {"type": "reset"}]
    report, _, _ = run(flow_of(steps, {"rtt": {"kind": "rtt"}}), tmp_path, target)
    assert outcome(report) == ("error", "FLOW_STEP_ERROR", 0)
    assert statuses(report) == ["failed", "skipped"]
    assert report["steps"][0]["detail"]["bytes"] == 1


def test_total_timeout_during_a_delay(tmp_path):
    flow = flow_of([{"type": "delay", "ms": 5000}], timeout_ms=1000)
    report, _, _ = run(flow, tmp_path)
    assert outcome(report) == ("failed", "FLOW_TOTAL_TIMEOUT", 0)
    assert report["steps"][0]["detail"] == {"ms": 5000, "last_lines": {}}
    assert report["steps"][0]["duration_ms"] == 965


def test_source_unavailable(tmp_path):
    target = SimulatedTarget()
    message = "找不到探针 DEMO-CMSIS-DAP-001 的虚拟串口"
    target.open_error = ToolError(message, code="FLOW_SOURCE_UNAVAILABLE", details={"source": "uart"})
    report, events, _ = run(FLOWS["boot_check"], tmp_path, target)
    assert report["result"] == "error"
    assert report["reason"] == {
        "code": "FLOW_SOURCE_UNAVAILABLE",
        "step": None,
        "message": message,
        "details": {"source": "uart"},
    }
    assert statuses(report) == ["skipped"] * 8 and [event["status"] for event in events] == ["skipped"] * 8
    assert [call[0] for call in target.calls] == ["open_sources", "snapshot", "close_sources"]
    assert (report["sources"], report["files"]["logs"], report["transcript"]) == ({}, [], [])


def test_other_errors_while_opening_sources(tmp_path):
    target = SimulatedTarget()
    target.open_error = ValueError("意外的错误")
    report, _, _ = run(FLOWS["boot_check"], tmp_path, target)
    assert report["reason"]["code"] == "FLOW_SOURCE_UNAVAILABLE"
    assert report["reason"]["details"] == {"error": {"code": None, "message": "意外的错误", "details": {}}}
    target = SimulatedTarget()
    target.open_error = Cancelled("已取消")
    report, _, target = run(FLOWS["boot_check"], tmp_path, target)
    assert outcome(report) == ("cancelled", "FLOW_CANCELLED", None)
    assert [call[0] for call in target.calls] == ["open_sources", "close_sources"]


def test_programming_error_is_a_step_error(tmp_path):
    target = SimulatedTarget()
    target.program_error = ToolError(
        "镜像文件不存在：missing.hex", code="IMAGE_NOT_FOUND", details={"path": "missing.hex"}
    )
    report, _, _ = run(FLOWS["boot_check"], tmp_path, target)
    assert outcome(report) == ("error", "FLOW_STEP_ERROR", 0)
    assert report["reason"]["message"] == "镜像文件不存在：missing.hex"
    assert report["steps"][0]["detail"] == {
        "files": [{"path": "examples/sample-firmware/sample.elf", "resolved": SAMPLE}],
        "error": {
            "code": "IMAGE_NOT_FOUND",
            "message": "镜像文件不存在：missing.hex",
            "details": {"path": "missing.hex"},
        },
    }
    assert statuses(report) == ["failed"] + ["skipped"] * 7
    assert report["snapshot"]["error"] is None


def test_transport_error(tmp_path):
    target = SimulatedTarget()
    target.poll_error = (target.at(650), TransportError("探针已断开"))
    report, _, target = run(FLOWS["boot_check"], tmp_path, target)
    assert outcome(report) == ("error", "FLOW_TRANSPORT_ERROR", 1)
    assert report["reason"]["message"] == "探针连接中断：探针已断开"
    assert report["steps"][1]["detail"]["error"] == {"code": None, "message": "探针已断开", "details": {}}
    assert report["snapshot"] is None and all(call[0] != "snapshot" for call in target.calls)
    assert target.calls[-1] == ("close_sources",)


def test_source_failure_during_a_wait(tmp_path):
    target = SimulatedTarget()
    target.source_errors["uart"] = "端口已断开"
    report, _, _ = run(FLOWS["boot_check"], tmp_path, target)
    # Step 2 still passes: its line arrived before; step 4 has to wait for new output.
    assert outcome(report) == ("error", "FLOW_SOURCE_UNAVAILABLE", 4)
    assert report["reason"]["message"] == "来源 uart 不可用：端口已断开"
    assert report["steps"][4]["detail"]["error"] == {
        "code": "FLOW_SOURCE_UNAVAILABLE",
        "message": "端口已断开",
        "details": {"source": "uart"},
    }


def test_cancel_during_a_wait(tmp_path):
    target = SimulatedTarget()
    target.cancel_at = target.at(660)
    report, events, target = run(FLOWS["boot_check"], tmp_path, target)
    assert report["result"] == "cancelled"
    assert report["reason"] == {"code": "FLOW_CANCELLED", "step": 1, "message": "已取消"}
    assert statuses(report) == ["passed", "cancelled"] + ["skipped"] * 6
    assert report["steps"][1]["duration_ms"] == 13 and "matched" not in report["steps"][1]["detail"]
    assert [event["status"] for event in events if event["index"] == 1] == ["running", "cancelled"]
    assert report["snapshot"] is None and all(call[0] != "snapshot" for call in target.calls)
    assert target.calls[-1] == ("close_sources",)


def test_cancel_during_programming(tmp_path):
    target = SimulatedTarget()
    target.program_error = Cancelled("已取消")
    report, _, target = run(FLOWS["selftest_fail"], tmp_path, target)
    assert outcome(report) == ("cancelled", "FLOW_CANCELLED", 0)
    assert statuses(report) == ["cancelled"] + ["skipped"] * 7
    assert "error" not in report["steps"][0]["detail"]
    assert all(call[0] != "snapshot" for call in target.calls)


def test_snapshot_options_and_failures(tmp_path):
    flow = dict(FLOWS["selftest_fail"], on_failure={"snapshot": True, "keep_halted": True})
    report, _, target = run(flow, tmp_path)
    assert report["snapshot"]["kept_halted"] is True and target.calls[-2][1] is True
    target = SimulatedTarget()
    target.snapshot_error = ToolError("读取快照失败：目标没有响应")
    report, _, _ = run(FLOWS["selftest_fail"], tmp_path / "again", target)
    assert report["snapshot"] == {"path": None, "error": "读取快照失败：目标没有响应", "kept_halted": False}
    assert outcome(report) == ("failed", "FLOW_FAIL_MATCHED", 4)


def test_reports_are_never_overwritten(tmp_path):
    first, _, _ = run(FLOWS["selftest_fail"], tmp_path)
    second, _, _ = run(FLOWS["selftest_fail"], tmp_path)
    stem = name()[:-5]
    assert name() == f"flow-{STARTED.astimezone():%Y%m%d-%H%M%S}-c2b7e15a.json"
    assert Path(first["files"]["report"]).name == name()
    assert Path(second["files"]["report"]).name == f"{stem}-2.json"
    assert Path(second["snapshot"]["path"]).name == f"{stem}-2.snapshot.json"
    assert json.loads(Path(first["files"]["report"]).read_text(encoding="utf-8")) == first


def test_report_directory_must_be_writable(tmp_path):
    blocker = tmp_path / "file"
    blocker.write_text("x", encoding="utf-8")
    target = SimulatedTarget()
    runner = FlowRunner(FLOWS["boot_check"], target, base_dir=str(ROOT), report_dir=str(blocker / "reports"))
    with pytest.raises(ToolError) as caught:
        runner.run()
    assert caught.value.code == "FLOW_REPORT_FAILED"
    assert (str(caught.value), caught.value.details) == (
        f"报告目录不可写：{blocker / 'reports'}",
        {"path": str(blocker / "reports")},
    )
    assert target.calls == [] and target.polls == []


def test_invalid_flow_is_refused_before_running(tmp_path):
    with pytest.raises(ToolError) as caught:
        FlowRunner(
            dict(FLOWS["boot_check"], version=2), SimulatedTarget(), base_dir=".", report_dir=str(tmp_path)
        )
    assert caught.value.code == "FLOW_INVALID" and caught.value.details["path"] == "version"


def test_transcript_keeps_the_last_5000_lines(tmp_path):
    flow = flow_of(
        [{"type": "observe", "source": "rtt", "duration_ms": 1000}],
        {"rtt": {"kind": "rtt"}},
        fail=[{"contains": "HardFault"}],
    )
    target = SimulatedTarget()
    for block in range(6):
        target.later(100 + block, "rtt", 0, "".join(f"line {block * 1000 + i}\n" for i in range(1000)))
    report, _, _ = run(flow, tmp_path, target)
    assert report["result"] == "passed" and report["steps"][0]["detail"]["lines"] == 6000
    assert (len(report["transcript"]), report["transcript_dropped"]) == (5000, 1000)
    assert (report["transcript"][0]["text"], report["transcript"][-1]["text"]) == ("line 1000", "line 5999")


def test_reset_delay_hex_send_and_paths(tmp_path):
    flow = flow_of(
        [
            {"type": "reset", "halt": True},
            {"type": "delay", "ms": 120},
            {"type": "send", "source": "uart", "hex": "73 65 6c 66 74 65 73 74 0d"},
            {"type": "wait", "source": "uart", "match": {"regex": r"selftest: (\d+) passed, (\d+) failed"}},
        ],
        {"rtt": {"kind": "rtt", "elf": "build/app.elf"}, "uart": {"kind": "serial", "port": "COM7"}},
        fail=[{"contains": "HardFault"}],
        record=False,
    )
    report, _, target = run(flow, tmp_path)
    assert report["result"] == "passed"
    assert target.calls[0][1]["rtt"]["elf"] == os.path.normpath(ROOT / "build" / "app.elf")
    assert target.calls[0][2] is None
    assert report["flow"]["definition"] == flow
    reset, delay, send, wait = report["steps"]
    assert reset["detail"] == {"reset_type": "default", "state": "HALTED"} and target.calls[1] == (
        "reset",
        True,
    )
    assert delay == {
        "index": 1,
        "type": "delay",
        "label": "延时 0.12 秒",
        "status": "passed",
        "started_ms": 55,
        "duration_ms": 120,
        "detail": {"ms": 120},
    }
    assert send["label"] == "发送到 uart：十六进制 73 65 6C 66 74 65 73 74 0D"
    assert send["detail"] == {
        "source": "uart",
        "bytes": 9,
        "hex": "73 65 6C 66 74 65 73 74 0D",
        "complete": True,
    }
    assert ("send", "uart", None, b"selftest\r") in target.calls
    assert wait["detail"]["matched"] == {
        "t_ms": 200,
        "offset_ms": 23,
        "channel": None,
        "line": "selftest: 3 passed, 0 failed",
        "groups": ["3", "0"],
        "partial": False,
    }


def test_a_prompt_without_newline_can_be_waited_for(tmp_path):
    flow = flow_of(
        [
            {"type": "wait", "source": "uart", "match": {"regex": "^uart> $"}, "timeout_ms": 1000},
            {"type": "observe", "source": "uart", "duration_ms": 100, "fail": [{"contains": "ERR"}]},
        ],
        {"uart": {"kind": "serial", "port": "COM7"}},
    )
    target = SimulatedTarget()
    target.later(100, "uart", None, "\x1b[32mready\x1b[0m\r\nuart")
    target.later(130, "uart", None, "> ")
    target.later(150, "uart", None, "\r\n[ERR] late\r\n")
    report, _, _ = run(flow, tmp_path, target)
    assert report["steps"][0]["detail"]["matched"] == {
        "t_ms": 130,
        "offset_ms": 95,
        "channel": None,
        "line": "uart> ",
        "groups": [],
        "partial": True,
    }
    # The rest of the matched line is not read again; the next line is the observation's.
    assert outcome(report) == ("failed", "FLOW_FAIL_MATCHED", 1)
    assert report["steps"][1]["detail"]["failed_by"]["line"] == "[ERR] late"
    assert [(line["text"], line["partial"]) for line in report["transcript"]] == [
        ("ready", False),
        ("uart> ", False),
        ("[ERR] late", False),
    ]
