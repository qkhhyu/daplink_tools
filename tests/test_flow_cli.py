"""daplink-flow (docs/flow-api.md#命令行-daplink-flow) with the demo target: exit codes, --port, --json, Ctrl+C."""

from __future__ import annotations

import copy
import json
import signal
import threading
from pathlib import Path

import pytest

from daplink_tools.flow.cli import main

ROOT = Path(__file__).resolve().parents[1]
FLOWS = json.loads((ROOT / "examples" / "flow-api.json").read_text(encoding="utf-8"))["flows"]
FIRMWARE = ROOT / "examples" / "sample-firmware" / "sample.elf"


def write_flow(folder: Path, name: str, **changes) -> Path:
    flow = copy.deepcopy(FLOWS[name])
    flow.update(changes)
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "firmware").mkdir(exist_ok=True)
    (folder / "firmware" / "sample.elf").write_bytes(FIRMWARE.read_bytes())
    for step in flow["steps"]:
        for file in step.get("files", []):
            file["path"] = "firmware/sample.elf"  # Relative to the flow file.
    path = folder / f"{name}.json"
    path.write_text(json.dumps(flow, ensure_ascii=False), encoding="utf-8")
    return path


def test_check_lists_the_steps_or_says_what_is_wrong(tmp_path, capsys):
    assert main(["check", str(write_flow(tmp_path, "boot_check"))]) == 0
    out = capsys.readouterr().out
    assert "8 个步骤" in out and "#2 等待 RTT 0：RTT ready" in out
    bad = tmp_path / "bad.json"
    bad.write_text(json.dumps({**FLOWS["boot_check"], "steps": []}), encoding="utf-8")
    assert main(["check", str(bad)]) == 2
    assert "FLOW_INVALID" in capsys.readouterr().err
    assert main(["check", str(tmp_path / "missing.json")]) == 2


def test_invalid_run_is_refused_before_connecting(tmp_path, monkeypatch):
    from daplink_tools.backends.demo import DemoBackend

    path = write_flow(tmp_path, "boot_check", steps=[])
    monkeypatch.setattr(DemoBackend, "connect", lambda *_: pytest.fail("invalid flow opened a session"))
    assert main(["run", str(path), "--demo", "--report-dir", str(tmp_path)]) == 2


def test_run_exit_codes_follow_the_result(tmp_path, capsys):
    reports = tmp_path / "reports"
    passed = write_flow(tmp_path, "boot_check")
    assert main(["run", str(passed), "--demo", "--report-dir", str(reports)]) == 0
    out = capsys.readouterr().out
    assert "#8 通过  观察 RTT 1.5 秒" in out and "结果：通过" in out and "报告：" in out
    failed = write_flow(tmp_path, "selftest_fail")
    assert main(["run", str(failed), "--demo", "--report-dir", str(reports), "--no-record"]) == 1
    out = capsys.readouterr().out
    assert "FLOW_FAIL_MATCHED" in out and ".snapshot.json" in out
    assert (
        len([path for path in reports.glob("flow-*.json") if not path.name.endswith(".snapshot.json")]) == 2
    )
    assert len(list(reports.glob("*.log"))) == 2  # Only the first run wrote logs.


def test_json_output_is_the_report(tmp_path, capsys):
    path = write_flow(tmp_path, "match_timeout")
    assert main(["run", str(path), "--demo", "--report-dir", str(tmp_path), "--json"]) == 1
    report = json.loads(capsys.readouterr().out)
    assert (
        report["format"] == "daplink-tools/flow-report" and report["reason"]["code"] == "FLOW_MATCH_TIMEOUT"
    )


def test_ports_replace_serial_sources(tmp_path, capsys):
    path = write_flow(tmp_path, "boot_check")
    assert main(["run", str(path), "--demo", "--report-dir", str(tmp_path), "--port", "uart=COM42"]) == 2
    assert "COM42" in capsys.readouterr().out
    assert main(["run", str(path), "--demo", "--report-dir", str(tmp_path), "--port", "rtt=COM1"]) == 2
    assert "不是流程的串口来源" in capsys.readouterr().err
    assert main(["run", str(path), "--demo", "--report-dir", str(tmp_path), "--port", "uart"]) == 2


def test_ctrl_c_cancels_at_a_safe_point_and_still_reports(tmp_path, capsys):
    waiting = {
        "steps": [{"type": "wait", "source": "rtt", "match": {"contains": "never"}, "timeout_ms": 60000}],
    }
    path = write_flow(tmp_path, "match_timeout", **waiting)
    threading.Timer(1.0, signal.raise_signal, (signal.SIGINT,)).start()
    assert main(["run", str(path), "--demo", "--report-dir", str(tmp_path)]) == 130
    captured = capsys.readouterr()
    assert "正在取消" in captured.err and "结果：已取消" in captured.out
    report = json.loads(next(tmp_path.glob("flow-*.json")).read_text(encoding="utf-8"))
    assert report["result"] == "cancelled"


def test_a_real_target_needs_a_probe(capsys):
    with pytest.raises(SystemExit) as caught:
        main(["run", "flow.json"])
    assert caught.value.code == 2 and "--probe" in capsys.readouterr().err
