"""The worker's backend router: the probe backend or OpenOCD (docs/debug-api.md#身份与发现), in simulation."""

from __future__ import annotations

import threading

import pytest
from test_rtt_worker import Worker

from daplink_tools.backends.demo import DemoBackend
from daplink_tools.backends.openocd_backend import OpenOcdBackend
from daplink_tools.backends.router import BackendRouter
from daplink_tools.core.models import OperationContext, ToolError
from daplink_tools.core.service import OperationService

PROBE = "DEMO-CMSIS-DAP-001"
OPENOCD = {"backend": "openocd", "probe_id": PROBE, "target": "nrf54l", "frequency": 4_000_000}


class Rig:
    def __init__(self, demo: str = "mixed", openocd: str = "normal", simulated: bool = True):
        self.events: list[dict] = []
        self.primary = DemoBackend(demo)
        self.openocd = OpenOcdBackend(self.events.append, simulated=simulated, sim_scenario=openocd)
        self.router = BackendRouter(self.primary, self.openocd)
        self.service = OperationService(self.router, self.events.append)
        self.ctx = OperationContext(threading.Event(), self.events.append)

    def run(self, command: str, params: dict | None = None) -> dict:
        return self.service.dispatch(command, params or {}, self.ctx)

    def states(self) -> list[tuple[str, str]]:
        return [(e["state"], e["reason"]) for e in self.events if e.get("event") == "openocd_state"]

    def close(self) -> None:
        self.service.shutdown()
        self.router.disconnect()


@pytest.fixture
def rig():
    value = Rig()
    yield value
    value.close()


def probes(found: dict) -> dict[str, dict]:
    return {probe["id"]: probe for probe in found["probes"]}


def test_recover_after_openocd_disconnect_uses_the_selected_probe_backend(rig):
    rig.run("connect", OPENOCD)
    connection = {"probe_id": PROBE, "target": "nrf54l"}
    with pytest.raises(ToolError, match="不一致"):
        rig.run("prepare", {"kind": "recover", "connection": connection})
    assert rig.openocd.connected
    rig.run("disconnect")
    plan = rig.run("prepare", {"kind": "recover", "connection": connection})
    result = rig.run("recover", {"token": plan["token"], "confirmation": "RECOVER"})
    assert result["verified_bytes"] == 0x17D000
    assert rig.router.active is rig.primary
    assert not rig.router.connected and not rig.openocd.connected


def test_discovery_says_which_backends_can_use_each_probe(rig):
    found = rig.run("discover")
    listed = probes(found)
    assert listed[f"cmsisdap:{PROBE}"]["backends"] == ["pyocd", "openocd"]
    assert listed["jlink:801000001"]["backends"] == ["pyocd"]  # OpenOCD drives CMSIS-DAP only.
    assert all(probe["backend"] == "pyocd" and "held_by" not in probe for probe in found["probes"])
    driver = found["drivers"][-1]
    assert driver["backend"] == "openocd" and driver["state"] == "available" and driver["version"] == "0.12.0"
    assert [d["probe_type"] for d in found["drivers"][:-1]] == ["cmsisdap", "jlink"]


def test_without_openocd_a_cmsis_dap_probe_offers_only_pyocd(tmp_path):
    rig = Rig(simulated=False)
    try:
        found = rig.run("discover", {"openocd": {"executable": str(tmp_path / "openocd.exe")}})
        driver = found["drivers"][-1]
        assert driver["state"] == "missing_dependency" and driver["code"] == "PROBE_DRIVER_UNAVAILABLE"
        assert probes(found)[f"cmsisdap:{PROBE}"]["backends"] == ["pyocd"]
        with pytest.raises(ToolError) as caught:
            rig.run("discover", {"openocd": "openocd.exe"})
        assert "对象" in str(caught.value)
    finally:
        rig.close()


def test_a_connection_goes_to_the_backend_it_names_and_the_other_lets_go(rig):
    rig.run("discover")  # The window always lists the probes first.
    info = rig.run("connect", {"probe_id": PROBE, "target": "nrf54l"})
    assert info["backend_id"] == "pyocd" and rig.primary.connected
    info = rig.run("connect", OPENOCD)
    assert info["backend_id"] == "openocd" and info["backend"] == "OpenOCD 0.12.0"
    assert not rig.primary.connected and rig.router.active is rig.openocd
    assert info["probe"] == "模拟探针 · 不访问硬件"  # From discovery, which the router remembers.
    assert "program" not in info["capabilities"] and {"gdb", "console", "read"} <= set(info["capabilities"])
    held = probes(rig.run("discover"))[f"cmsisdap:{PROBE}"]
    assert held["held_by"] == "openocd" and held["connectable"]
    info = rig.run("connect", {"probe_id": PROBE, "target": "nrf54l"})
    assert info["backend_id"] == "pyocd" and not rig.openocd.connected
    assert (
        rig.states()[-2:] == [("stopping", "connect"), ("stopped", "connect")]
        or rig.states()[-1][0] == "stopped"
    )
    with pytest.raises(ToolError) as caught:
        rig.run("connect", {**OPENOCD, "probe_type": "jlink", "probe_id": "801000001"})
    assert caught.value.code == "PROBE_TYPE_UNSUPPORTED"
    assert not rig.router.connected


def test_openocd_rechecks_duplicate_serial_before_starting(rig):
    rig.run("discover")
    rig.primary.scenario = "duplicate_serial"
    with pytest.raises(ToolError) as caught:
        rig.run("connect", OPENOCD)
    assert caught.value.code == "PROBE_ID_AMBIGUOUS"
    assert caught.value.details["backend"] == "openocd"
    assert not rig.states() and not rig.router.connected


@pytest.mark.parametrize("command", ["gdb_start", "gdb_stop"])
def test_gdb_restart_rechecks_probe_after_openocd_releases_it(rig, command):
    rig.run("connect", OPENOCD)
    if command == "gdb_stop":
        rig.run("gdb_start", {"port": 0})
    rig.primary.scenario = "duplicate_serial"
    with pytest.raises(ToolError) as caught:
        rig.run(command, {"port": 0} if command == "gdb_start" else {})
    assert caught.value.code == "PROBE_ID_AMBIGUOUS"
    assert not rig.router.connected and not rig.service.gdb.running
    assert rig.states()[-2:] == [("stopping", command), ("stopped", "start_failed")]


def test_console_invalidates_old_previews(rig):
    rig.run("connect", OPENOCD)
    plan = rig.run("prepare", {"kind": "write", "address": 0x20000000, "data": "AA"})
    rig.run("openocd_command", {"command": "halt"})
    with pytest.raises(ToolError, match="失效"):
        rig.run("execute", {"token": plan["token"]})


def test_a_probe_held_by_openocd_stays_listed_when_its_driver_cannot_see_it():
    rig = Rig(demo="no_probes")  # The probe driver finds nothing, as with a CMSIS-DAP v2 held open.
    try:
        rig.run("connect", OPENOCD)
        found = rig.run("discover")
        assert [probe["id"] for probe in found["probes"]] == [f"cmsisdap:{PROBE}"]
        probe = found["probes"][0]
        assert probe["held_by"] == "openocd" and probe["backends"] == ["pyocd", "openocd"]
        rig.run("disconnect")
        assert rig.run("discover")["probes"] == []
    finally:
        rig.close()


def test_the_console_works_only_through_openocd(rig):
    with pytest.raises(ToolError) as caught:
        rig.run("openocd_command", {"command": "targets"})
    assert caught.value.code == "OPENOCD_NOT_ACTIVE"
    rig.run("connect", {"probe_id": PROBE, "target": "nrf54l"})
    with pytest.raises(ToolError) as caught:
        rig.run("openocd_command", {"command": "targets"})
    assert caught.value.code == "OPENOCD_NOT_ACTIVE"
    rig.run("connect", OPENOCD)
    result = rig.run("openocd_command", {"command": "flash banks"})
    assert result["command"] == "flash banks" and result["code"] == 0 and "elapsed_ms" in result
    failed = rig.run("openocd_command", {"command": "no_such_command"})
    assert failed["code"] == 1 and failed["output"]
    with pytest.raises(ToolError):
        rig.run("openocd_command", {"command": ""})


def test_the_gdb_service_through_openocd_restarts_it_but_not_on_disconnect(rig):
    rig.run("connect", OPENOCD)
    snapshot = rig.run("gdb_start", {"port": 0, "local_only": True})
    assert snapshot["backend"] == "openocd" and snapshot["state"] == "listening" and snapshot["port"]
    with pytest.raises(ToolError) as caught:
        rig.run("read", {"address": "0x20000000", "length": "16"})
    assert caught.value.code == "TARGET_OWNED_BY_GDB"
    assert rig.run("openocd_command", {"command": "targets"})["code"] == 0  # Allowed while GDB owns it.
    with pytest.raises(ToolError) as caught:
        rig.run("gdb_start", {"port": 0, "local_only": True})
    assert caught.value.code == "GDB_ALREADY_RUNNING"
    stopped = rig.run("gdb_stop")
    assert stopped["state"] == "stopped" and stopped["target_state"] == "RUNNING"
    with pytest.raises(ToolError) as caught:
        rig.run("gdb_start", {"port": 0, "local_only": False})
    assert caught.value.code == "GDB_UNSUPPORTED"  # OpenOCD's bindto would open the Tcl port too.
    rig.run("gdb_start", {"port": 0, "local_only": True})
    before = len(rig.states())
    rig.run("disconnect")
    assert rig.states()[before:] == [("stopping", "disconnect"), ("stopped", "disconnect")]
    assert rig.service.gdb.snapshot()["state"] == "stopped" and not rig.router.connected


def seen(worker: Worker, predicate) -> dict:
    """An event that came before the result just read, or the next one that matches."""
    return next((event for event in worker.events if predicate(event)), None) or worker.wait(predicate)


def test_the_worker_runs_openocd_and_reports_its_exit():
    worker = Worker()
    try:
        found = worker.request("discover", {})
        assert found["drivers"][-1]["backend"] == "openocd"
        info = worker.request("connect", OPENOCD)
        assert info["backend_id"] == "openocd"
        seen(worker, lambda e: e["event"] == "openocd_state" and e["state"] == "running")
        output = seen(worker, lambda e: e["event"] == "openocd_output" and e["lines"])
        assert all(set(line) == {"time", "text"} for line in output["lines"])
        assert worker.request("openocd_command", {"command": "flash banks"})["code"] == 0
        failed = worker.request("openocd_command", {"command": "shutdown"}, error=True)
        assert failed["connected"] is False  # The process ended: the connection is gone.
        exited = seen(worker, lambda e: e["event"] == "openocd_state" and e["state"] == "exited")
        assert exited["reason"] == "process_exit" and exited["time"].endswith("+00:00")
        refused = worker.request("read", {"address": "0x20000000", "length": "16"}, error=True)
        assert refused["connected"] is False
        assert worker.request("connect", {"probe_id": PROBE, "target": "nrf54l"})["backend_id"] == "pyocd"
    finally:
        worker.close()


def test_a_failed_openocd_start_is_reported_with_its_output():
    worker = Worker(extra=("--openocd-scenario", "busy"))
    try:
        failed = worker.request("connect", OPENOCD, error=True)
        assert failed["code"] == "PROBE_BUSY" and failed["connected"] is False
        assert failed["details"]["backend"] == "openocd" and failed["details"]["output"]
        assert worker.request("connect", {"probe_id": PROBE, "target": "nrf54l"})["backend_id"] == "pyocd"
    finally:
        worker.close()
