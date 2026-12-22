"""Core snapshots and register reads through the service and the worker process (demo backend), checked
against examples/fault-api.json (docs/fault-api.md#测试与验收)."""

import base64
import json
from pathlib import Path

import pytest
from test_rtt_worker import Worker

from daplink_tools.backends import demo_fault
from daplink_tools.backends.demo import DemoBackend
from daplink_tools.core.diagnostics import SCB, MmioFault, mmio_request, snapshot_request
from daplink_tools.core.elf import load_elf
from daplink_tools.core.fault import analyse
from daplink_tools.core.models import Cancelled, ConnectionConfig, OperationContext, ToolError
from daplink_tools.core.service import OperationService

ROOT = Path(__file__).resolve().parents[1]
EXAMPLE = json.loads((ROOT / "examples" / "fault-api.json").read_text(encoding="utf-8"))
SCENARIOS = EXAMPLE["core_snapshot"]["scenarios"]
REQUEST = EXAMPLE["core_snapshot"]["request"]


def connected(scenario: str = "fault"):
    backend = DemoBackend(scenario)
    backend.connect(ConnectionConfig(probe_id="DEMO-CMSIS-DAP-001"))
    return backend, OperationService(backend)


def snapshot(service, params=REQUEST, ctx=None) -> dict:
    return service.dispatch("core_snapshot", params, ctx or OperationContext())


def assert_example(result: dict, name: str) -> None:
    """The snapshot equals the example's, all but the wall time it was taken at."""
    expected = SCENARIOS[name]["snapshot"]
    assert set(result) == set(expected)
    for key in expected:
        if key != "time":
            assert result[key] == expected[key], key
    assert result["time"][:2] == "20" and result["time"][10] == "T"


# --- the demo target reproduces the example --------------------------------------------------------------


@pytest.mark.parametrize(
    ("core", "name"), [(demo_fault.FAULT, "usage_fault"), (demo_fault.RUNNING, "running")]
)
def test_the_demo_core_is_the_example_core(core, name):
    expected = SCENARIOS[name]["snapshot"]
    assert core["registers"] == expected["registers"]
    assert core["system"] == expected["system"]
    assert core["system_ns"] == expected["system_ns"]
    (stack,) = [m for m in expected["memory"] if m["role"] == "stack"]
    assert core["stack"] == (stack["address"], base64.b64decode(stack["data"]))


def test_the_demo_flash_holds_the_sample_firmware():
    elf = load_elf(ROOT / "examples" / "sample-firmware" / "sample.elf")
    assert elf.content(0, len(demo_fault.SAMPLE_IMAGE)) == demo_fault.SAMPLE_IMAGE


def test_a_snapshot_of_the_faulted_demo_is_the_example():
    backend, service = connected()
    taken = snapshot(service)
    assert_example(taken, "usage_fault")
    assert backend.state == "RUNNING"  # Paused for the read, then resumed
    elf = load_elf(ROOT / "examples" / "sample-firmware" / "sample.elf")
    report = analyse(taken, elf)
    expected = SCENARIOS["usage_fault"]["report"]
    assert (report["kind"], report["backtrace"], report["elf"]) == (
        expected["kind"],
        expected["backtrace"],
        expected["elf"],
    )


def test_after_a_reset_the_demo_runs_without_a_fault():
    backend, service = connected()
    backend.control("reset", "default")
    assert_example(snapshot(service, {**REQUEST, "halt": False}), "not_halted")  # Before any debug halt
    assert_example(snapshot(service), "running")


def test_a_debug_connection_without_secure_access(monkeypatch):
    backend, service = connected()
    backend.control("reset", "default")
    expected = SCENARIOS["nonsecure_session"]["snapshot"]
    backend._set_core(
        {**demo_fault.RUNNING, "registers": expected["registers"], "system": expected["system"]}
    )
    monkeypatch.setattr(backend, "security_state", lambda: "nonsecure")
    assert_example(snapshot(service), "nonsecure_session")  # DHCSR.S_SDE is clear: no Secure reads


def test_the_demo_peripherals_answer_the_example_reads():
    _, service = connected()
    result = service.dispatch("read_mmio", EXAMPLE["read_mmio"]["request"], OperationContext())
    assert result == EXAMPLE["read_mmio"]["result"]


# --- pausing and resuming -----------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("before", "params", "halted", "after"),
    [
        ("RUNNING", {}, True, "RUNNING"),
        ("SLEEPING", {}, True, "RUNNING"),
        ("RUNNING", {"keep_halted": True}, True, "HALTED"),
        ("HALTED", {}, False, "HALTED"),
        ("LOCKUP", {}, True, "HALTED"),
        ("RESET", {}, True, "HALTED"),
        ("RUNNING", {"halt": False}, False, "RUNNING"),
    ],
)
def test_the_cpu_is_resumed_only_when_the_snapshot_paused_it(before, params, halted, after):
    backend, service = connected()
    backend.state = before
    taken = snapshot(service, params)
    assert (taken["state_before"], taken["halted"], taken["state_after"]) == (before, halted, after)
    assert backend.state == after
    assert bool(taken["registers"]) == (halted or before == "HALTED")
    assert "warning" not in taken


def test_a_failed_read_resumes_the_cpu(monkeypatch):
    backend, service = connected()

    def lost(names):
        raise OSError("USB 连接断开（模拟）")

    monkeypatch.setattr(backend, "read_core_registers", lost)
    with pytest.raises(OSError):
        snapshot(service)
    assert backend.state == "RUNNING"


def test_a_cancelled_snapshot_resumes_the_cpu():
    backend, service = connected()
    ctx = OperationContext()
    ctx.cancel.set()
    with pytest.raises(Cancelled):
        snapshot(service, ctx=ctx)
    assert backend.state == "RUNNING"


def test_a_resume_that_fails_is_a_warning(monkeypatch):
    backend, service = connected()
    control = backend.control

    def refuse(action, reset_type):
        if action == "resume":
            raise ToolError("目标没有响应（模拟）")
        return control(action, reset_type)

    monkeypatch.setattr(backend, "control", refuse)
    taken = snapshot(service)
    assert taken["warning"] == "读取完成，但恢复运行失败：目标没有响应（模拟）"
    assert (taken["state_after"], taken["registers"]["pc"]) == ("HALTED", 0x52)


# --- what is read -----------------------------------------------------------------------------------------


def test_registers_that_cannot_be_read_are_listed_with_the_reason(monkeypatch):
    backend, service = connected()
    read_mmio, read_core = backend.read_mmio, backend.read_core_registers

    def mmio(address, width):
        if address == SCB["hfsr"]:
            raise ToolError("读不到（模拟）")
        if address == SCB["sfsr"]:
            raise MmioFault("安全区域（模拟）", kind="secure")
        return read_mmio(address, width)

    def core(names):
        if "basepri" in names:
            raise ToolError("寄存器读取失败（模拟）")
        return read_core(names)

    monkeypatch.setattr(backend, "read_mmio", mmio)
    monkeypatch.setattr(backend, "read_core_registers", core)
    taken = snapshot(service)
    assert taken["unreadable"] == {"basepri": "error", "hfsr": "error", "sfsr": "secure"}
    assert taken["errors"] == {"basepri": "寄存器读取失败（模拟）", "hfsr": "读不到（模拟）"}
    assert "basepri" not in taken["registers"] and taken["registers"]["faultmask"] == 0  # One at a time
    assert "hfsr" not in taken["system"] and "sfsr" not in taken["system"]


def test_a_lost_connection_while_reading_system_registers_is_not_an_unreadable_entry(monkeypatch):
    backend, service = connected()

    def lost(address, width):
        raise OSError("USB 连接断开（模拟）")

    monkeypatch.setattr(backend, "read_mmio", lost)
    with pytest.raises(OSError):
        snapshot(service)
    assert backend.state == "RUNNING"


def test_a_core_without_the_security_extension_and_fault_status_registers(monkeypatch):
    backend, service = connected()
    core = {"name": "Cortex-M0+", "architecture": "ARMv6-M", "security_extension": False, "fpu": False}
    monkeypatch.setattr(backend, "core_info", lambda: core)
    taken = snapshot(service)
    assert list(taken["registers"]) == [
        *(f"r{n}" for n in range(13)),
        *("sp", "lr", "pc", "xpsr", "msp", "psp", "control", "primask"),
    ]
    assert list(taken["system"]) == [
        "cpuid",
        "icsr",
        "vtor",
        "aircr",
        "ccr",
        "shcsr",
        "dfsr",
        "dhcsr",
        "demcr",
    ]
    assert (taken["core"], taken["security_state"], taken["unreadable"]) == (core, None, {})
    assert "system_ns" not in taken


def test_stack_and_code_lengths_follow_the_request():
    _, service = connected()
    taken = snapshot(service, {"stack_bytes": 16, "code_bytes": 0})
    assert [(m["role"], m.get("register"), m["address"], m["length"]) for m in taken["memory"]] == [
        ("stack", "msp", 0x2003FFB0, 16),
        ("vectors", None, 0, 64),
    ]
    assert taken["request"] == {"halt": True, "keep_halted": False, "stack_bytes": 16, "code_bytes": 0}


def test_snapshot_request_defaults():
    assert snapshot_request({}) == {"halt": True, "keep_halted": False, "stack_bytes": 1024, "code_bytes": 32}
    assert snapshot_request({"stack_bytes": "0x4000", "code_bytes": 256})["stack_bytes"] == 16384


@pytest.mark.parametrize(
    "params",
    [
        {"halt": "yes"},
        {"keep_halted": 1},
        {"stack_bytes": 16385},
        {"code_bytes": 257},
        {"stack_bytes": "lots"},
    ],
)
def test_snapshot_requests_are_checked(params):
    with pytest.raises(ToolError):
        snapshot_request(params)


# --- read_mmio --------------------------------------------------------------------------------------------


def test_each_register_is_one_read_and_a_failure_stays_in_its_entry(monkeypatch):
    backend, service = connected()
    read_mmio = backend.read_mmio

    def mmio(address, width):
        if address == 0x50000000:
            raise MmioFault("读取失败：安全外设（模拟）", kind="secure")
        if address == 0x50000004:
            raise ToolError("探针返回 FAULT 应答")
        return read_mmio(address, width)

    monkeypatch.setattr(backend, "read_mmio", mmio)
    registers = [
        {"address": "0x40011401", "width": 8},
        {"address": 0x40011400, "width": 16},
        {"address": 0x50000000, "width": 32},
        {"address": 0x50000004},
        {"address": 0, "width": 32},  # The initial SP in the vector table
    ]
    result = service.dispatch("read_mmio", {"registers": registers}, OperationContext())
    assert result == {
        "values": [
            {"address": 0x40011401, "width": 8, "value": 0x03},
            {"address": 0x40011400, "width": 16, "value": 0x0301},
            {"address": 0x50000000, "width": 32, "error": "secure", "message": "读取失败：安全外设（模拟）"},
            {
                "address": 0x50000004,
                "width": 32,
                "error": "error",
                "message": "读取失败：探针返回 FAULT 应答",
            },
            {"address": 0, "width": 32, "value": 0x20040000},
        ],
        "state": "RUNNING",
    }


def test_a_lost_connection_stops_the_register_reads(monkeypatch):
    backend, service = connected()

    def lost(address, width):
        raise OSError("USB 连接断开（模拟）")

    monkeypatch.setattr(backend, "read_mmio", lost)
    with pytest.raises(OSError):
        service.dispatch("read_mmio", EXAMPLE["read_mmio"]["request"], OperationContext())


@pytest.mark.parametrize(
    "registers",
    [
        None,
        [],
        [{"address": 0x40011140}] * 1025,
        [{"address": 0x40011140, "width": 24}],
        [{"address": 0x40011140, "width": True}],
        [{"address": 0x40011141, "width": 16}],
        [{"address": 0x40011142, "width": 32}],
        [{"address": "nowhere"}],
        ["0x40011140"],
    ],
)
def test_register_reads_are_checked(registers):
    with pytest.raises(ToolError):
        mmio_request({"registers": registers})


def test_register_reads_need_a_connection():
    service = OperationService(DemoBackend("fault"))
    with pytest.raises(ToolError):
        service.dispatch("read_mmio", EXAMPLE["read_mmio"]["request"], OperationContext())
    with pytest.raises(ToolError):
        snapshot(service)


# --- the worker process -----------------------------------------------------------------------------------


@pytest.fixture
def worker():
    worker = Worker("fault")
    yield worker
    worker.close()


def test_the_worker_takes_snapshots_and_reads_registers(worker):
    info = worker.request("connect", {"probe_id": "DEMO-CMSIS-DAP-001", "connect_mode": "attach"})
    assert {"core_snapshot", "read_mmio"} <= set(info["capabilities"]) and info["svd"] is None
    worker.request("watch_start", {"ranges": [{"address": "0x20000000", "length": 4}], "interval_ms": 50})
    assert_example(worker.request("core_snapshot", REQUEST), "usage_fault")
    states = [(e["state"], e["reason"]) for e in worker.events if e["event"] == "watch_state"]
    assert states[-2:] == [("paused", "operation"), ("running", "operation_complete")]
    assert worker.request("read_mmio", EXAMPLE["read_mmio"]["request"]) == EXAMPLE["read_mmio"]["result"]
    refused = worker.request("read_mmio", {"registers": []}, error=True)
    assert "1 到 1024" in refused["message"]
