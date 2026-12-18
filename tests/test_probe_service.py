"""Multi-probe identity through the service, the worker process and the RTT command line (demo only)."""

import json
import subprocess
import sys

import pytest

from daplink_tools.backends.demo import DemoBackend
from daplink_tools.core.models import OperationContext, ToolError
from daplink_tools.core.service import OperationService

JLINK = {"probe_type": "jlink", "probe_id": "801000001"}


def run(service, command, params=None):
    return service.dispatch(command, params or {}, OperationContext())


def test_discovery_reports_drivers_and_typed_simulated_probes():
    found = run(OperationService(DemoBackend()), "discover")
    assert found["probe_schema"] == 2 and found["backend"] == "pyocd"
    assert [probe["id"] for probe in found["probes"]] == ["cmsisdap:DEMO-CMSIS-DAP-001", "jlink:801000001"]
    assert all(probe["simulated"] is True and probe["backend"] == "pyocd" for probe in found["probes"])
    assert [(item["probe_type"], item["state"]) for item in found["drivers"]] == [
        ("cmsisdap", "available"),
        ("jlink", "available"),
    ]
    assert found["targets"] == ["nrf54l", "cortex_m"]


def test_each_type_connects_with_its_own_identity_and_old_requests_mean_cmsis_dap():
    service = OperationService(DemoBackend())
    info = run(service, "connect", JLINK)
    assert (info["probe_type"], info["probe_id"], info["probe_key"]) == (
        "jlink",
        "801000001",
        "jlink:801000001",
    )
    assert info["backend_id"] == "pyocd" and info["actual_frequency"] is None
    assert info["transport_capabilities"] == ["swd"] and "rtt" in info["capabilities"]
    run(service, "disconnect")
    info = run(service, "connect", {"probe_id": "DEMO-CMSIS-DAP-001"})  # Request from before probe types.
    assert info["probe_type"] == "cmsisdap" and service.backend.config.probe_type == "cmsisdap"


@pytest.mark.parametrize(
    "scenario, params, code",
    [
        ("missing_sdk", JLINK, "PROBE_DRIVER_UNAVAILABLE"),
        ("jlink_busy", JLINK, "PROBE_BUSY"),
        ("duplicate_serial", {"probe_id": "DEMO-CMSIS-DAP-001"}, "PROBE_ID_AMBIGUOUS"),
        ("no_probes", {"probe_id": "DEMO-CMSIS-DAP-001"}, "PROBE_NOT_FOUND"),
        ("mixed", {"probe_type": "jlink", "probe_id": "DEMO-CMSIS-DAP-001"}, "PROBE_NOT_FOUND"),
        ("mixed", {"probe_type": "stlink", "probe_id": "DEMO-CMSIS-DAP-001"}, "PROBE_TYPE_UNSUPPORTED"),
        ("mixed", {"backend": "openocd", "probe_id": "DEMO-CMSIS-DAP-001"}, "BACKEND_UNSUPPORTED"),
    ],
)
def test_connection_failures_carry_a_code_and_leave_nothing_connected(scenario, params, code):
    service = OperationService(DemoBackend(scenario))
    with pytest.raises(ToolError) as error:
        run(service, "connect", {"target": "nrf54l", **params})
    assert error.value.code == code
    assert error.value.details["probe_id"] == params["probe_id"]
    assert not service.backend.connected


def test_scenarios_show_what_the_window_must_explain():
    missing = run(OperationService(DemoBackend("missing_sdk")), "discover")
    assert [probe["probe_type"] for probe in missing["probes"]] == ["cmsisdap"]
    assert missing["drivers"][1]["state"] == "missing_dependency"
    (twins, jlink) = run(OperationService(DemoBackend("duplicate_serial")), "discover")["probes"]
    assert twins["connectable"] is False and twins["instance_count"] == 2 and jlink["connectable"] is True
    assert run(OperationService(DemoBackend("no_probes")), "discover")["probes"] == []
    with pytest.raises(ValueError):
        DemoBackend("unknown")


def worker_events(*flags, requests=()):
    lines = [
        json.dumps({"id": str(index), "command": command, "params": params})
        for index, (command, params) in enumerate(requests, 1)
    ]
    result = subprocess.run(
        [sys.executable, "-m", "daplink_tools", "--worker", *flags],
        input="".join(line + "\n" for line in lines),
        capture_output=True,
        encoding="utf-8",
        timeout=20,
    )
    return result, [json.loads(line) for line in result.stdout.splitlines()]


def test_worker_errors_carry_code_and_details_next_to_the_message():
    # Piped requests run before the end of input cancels anything still queued; discover is quick.
    import time

    process = subprocess.Popen(
        [sys.executable, "-m", "daplink_tools", "--worker", "--demo", "--demo-scenario", "jlink_busy"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        encoding="utf-8",
        bufsize=1,
    )
    try:
        assert json.loads(process.stdout.readline())["event"] == "ready"
        events = {}
        for task, (command, params) in {"1": ("discover", {}), "2": ("connect", JLINK)}.items():
            process.stdin.write(json.dumps({"id": task, "command": command, "params": params}) + "\n")
            process.stdin.flush()
            deadline = time.monotonic() + 10
            while task not in events and time.monotonic() < deadline:
                event = json.loads(process.stdout.readline())
                if event.get("id") == task:
                    events[task] = event
        assert events["1"]["event"] == "result" and events["1"]["result"]["probe_schema"] == 2
        error = events["2"]
        assert error["event"] == "error" and error["code"] == "PROBE_BUSY"
        assert error["details"] == {"backend": "pyocd", "probe_type": "jlink", "probe_id": "801000001"}
        assert "占用" in error["message"] and error["type"] == "ToolError" and error["connected"] is False
    finally:
        process.stdin.write(json.dumps({"id": "end", "command": "shutdown"}) + "\n")
        process.stdin.close()
        process.wait(timeout=10)
        process.stdout.close()


def test_worker_refuses_an_unknown_demo_scenario_and_scenarios_without_demo():
    result, _ = worker_events("--demo", "--demo-scenario", "nonsense")
    assert result.returncode == 2 and "nonsense" in result.stderr
    result, _ = worker_events("--demo-scenario", "missing_sdk")
    assert result.returncode == 2


def test_rtt_command_line_lists_both_types_and_captures_through_a_jlink(capsys, tmp_path):
    from daplink_tools.rtt.cli import main

    assert main(["--demo", "--list"]) == 0
    listed = json.loads(capsys.readouterr().out)
    assert [probe["probe_type"] for probe in listed["probes"]] == ["cmsisdap", "jlink"]
    flags = ["--address", "0x20010000", "--duration", "0.5", "--json", "--no-record"]
    assert main(["--demo", "--probe-type", "jlink", *flags]) == 0
    events = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert any(event["event"] == "rtt_data" for event in events)
    assert main(["--demo", "--probe-type", "jlink", "--probe", "DEMO-CMSIS-DAP-001", "--no-record"]) == 1
    assert "PROBE_NOT_FOUND" in capsys.readouterr().err
