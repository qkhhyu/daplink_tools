"""The OpenOCD backend, its process handling and the simulated OpenOCD (docs/debug-api.md#openocd-后端).

Everything runs against backends/openocd_sim.py; the installed OpenOCD, when present, is only started
with ``noinit`` so no probe is opened.
"""

from __future__ import annotations

import json
import os
import queue
import re
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from daplink_tools.backends import demo_fault, openocd_backend
from daplink_tools.backends.demo import DEMO_SETTINGS, DEMO_SETTINGS_ADDRESS, SAMPLE_DATA, SAMPLE_TICK
from daplink_tools.backends.demo_gdb import listen_socket
from daplink_tools.backends.openocd_backend import (
    OpenOcdBackend,
    command_line,
    driver_status,
    md_values,
    parse_settings,
    sim_program,
)
from daplink_tools.backends.openocd_process import (
    COMMAND_FAILED,
    MIN_VERSION,
    REPLY_MARK,
    START_FAILED,
    OpenOcdProcess,
    TclClient,
    classify_start_failure,
    executable_version,
    find_executable,
    free_port,
    parse_reply,
    scripts_dir,
    tcl_join,
    tcl_split,
    tcl_word,
    version_tuple,
    wrap,
)
from daplink_tools.core import diagnostics, probes
from daplink_tools.core.diagnostics import MmioFault
from daplink_tools.core.errors import ToolError
from daplink_tools.core.models import ConnectionConfig, EraseUnit, OperationContext, Segment

ROOT = Path(__file__).resolve().parents[1]
SAMPLE = json.loads((ROOT / "examples" / "debug-api.json").read_text(encoding="utf-8"))
# The installed OpenOCD, found like the tool finds it (PATH, then the install folders), or the one
# DAPLINK_TEST_OPENOCD names; the test that runs it is skipped without one.
REAL_OPENOCD = find_executable(os.environ.get("DAPLINK_TEST_OPENOCD", ""))
SERIAL = "DEMO-CMSIS-DAP-001"
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def connection(**changes) -> ConnectionConfig:
    data = {"probe_id": SERIAL, "target": "nrf54l", "frequency": 4_000_000, "backend": "openocd", **changes}
    return ConnectionConfig.from_dict(data)


def wait_for(condition, timeout: float = 5.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if condition():
            return True
        time.sleep(0.02)
    return condition()


def states(events: list[dict]) -> list[tuple[str, str]]:
    return [(event["state"], event["reason"]) for event in events if event["event"] == "openocd_state"]


def output(events: list[dict]) -> list[str]:
    return [
        line["text"]
        for event in list(events)
        if event["event"] == "openocd_output"
        for line in event["lines"]
    ]


def pid_alive(pid: int) -> bool:
    if sys.platform == "win32":
        import ctypes
        from ctypes import wintypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.OpenProcess.restype = wintypes.HANDLE
        kernel32.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
        kernel32.GetExitCodeProcess.argtypes = (wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD))
        kernel32.CloseHandle.argtypes = (wintypes.HANDLE,)
        handle = kernel32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
        if not handle:
            return False
        try:
            code = wintypes.DWORD()
            kernel32.GetExitCodeProcess(handle, ctypes.byref(code))
            return code.value == 259  # STILL_ACTIVE
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    return True


@pytest.fixture
def sim():
    """Simulated OpenOCD backends; every process they started is gone after the test."""
    created: list[OpenOcdBackend] = []

    def make(scenario: str = "normal") -> OpenOcdBackend:
        events: list[dict] = []
        backend = OpenOcdBackend(events.append, simulated=True, sim_scenario=scenario)
        backend.events = events
        created.append(backend)
        return backend

    yield make
    for backend in created:
        backend.disconnect()
    for backend in created:
        for pid in {
            event["pid"] for event in backend.events if event["event"] == "openocd_state" and event["pid"]
        }:
            assert wait_for(lambda pid=pid: not pid_alive(pid)), f"process {pid} still running"


# --- command line and settings ----------------------------------------------------------------------------


def test_command_line_matches_the_contract():
    sample = SAMPLE["openocd_connect"]
    config = ConnectionConfig.from_dict(sample["request"])
    expected = sample["command_line"]
    settings = parse_settings(config)
    assert command_line([expected[0]], config, settings, expected[2], 63414) == expected
    with_gdb = command_line([expected[0]], config, settings, expected[2], 63414, 3333)
    assert with_gdb[-4:] == ["-c", "gdb port 3333", "-c", "init"]
    extra = parse_settings(connection(openocd={"commands": ["set FOO 1", "  "], "startup_timeout_ms": 2000}))
    argv = command_line(["openocd"], connection(), extra, None, 5000)
    assert argv[:9] == [
        "openocd",
        "-f",
        "interface/cmsis-dap.cfg",
        "-c",
        f"adapter serial {SERIAL}",
        "-c",
        "adapter speed 4000",
        "-f",
        "target/nordic/nrf54l.cfg",
    ]
    assert argv[9:13] == ["-c", "set FOO 1", "-c", "bindto 127.0.0.1"]
    assert extra.startup_timeout_ms == 2000
    slow = command_line(["openocd"], connection(frequency=1_500), extra, None, 5000)
    assert "adapter speed 1" in slow


@pytest.mark.parametrize(
    ("changes", "code", "field"),
    [
        ({"probe_type": "jlink", "probe_id": "801000001"}, probes.TYPE_UNSUPPORTED, None),
        ({"connect_mode": "under-reset"}, "OPENOCD_CONFIG_INVALID", "connect_mode"),
        ({"reset_type": "hardware"}, "OPENOCD_CONFIG_INVALID", "reset_type"),
        ({"pack": "Nordic.pack"}, "OPENOCD_CONFIG_INVALID", "pack"),
        ({"probe_id": "DEMO 001"}, "OPENOCD_CONFIG_INVALID", "probe_id"),
        ({"probe_id": "DEMO{001}"}, "OPENOCD_CONFIG_INVALID", "probe_id"),
        ({"probe_id": "DEMO\\001"}, "OPENOCD_CONFIG_INVALID", "probe_id"),
        ({"probe_id": "DEMO[exec]"}, "OPENOCD_CONFIG_INVALID", "probe_id"),
        ({"openocd": {"commands": ["echo x"] * 33}}, "OPENOCD_CONFIG_INVALID", "openocd.commands"),
        ({"openocd": {"commands": ["x" * 513]}}, "OPENOCD_CONFIG_INVALID", "openocd.commands"),
        ({"openocd": {"startup_timeout_ms": 1000}}, "OPENOCD_CONFIG_INVALID", "openocd.startup_timeout_ms"),
        ({"openocd": {"startup_timeout_ms": True}}, "OPENOCD_CONFIG_INVALID", "openocd.startup_timeout_ms"),
        ({"openocd": {"interface": "../evil.cfg"}}, "OPENOCD_CONFIG_INVALID", "openocd.interface"),
        (
            {"openocd": {"target_config": "C:/no/such/target.cfg"}},
            "OPENOCD_CONFIG_INVALID",
            "openocd.target_config",
        ),
        ({"target": "cortex_m"}, "OPENOCD_CONFIG_INVALID", "openocd.target_config"),
    ],
)
def test_unsupported_settings_are_refused_before_starting(sim, changes, code, field):
    backend = sim()
    with pytest.raises(ToolError) as error:
        backend.connect(connection(**changes))
    assert error.value.code == code
    if field is not None:
        assert error.value.details["field"] == field
    else:
        assert error.value.details["backend"] == "openocd"
        assert str(error.value) == SAMPLE["errors"][1]["message"]
    if field == "connect_mode":
        assert str(error.value) == SAMPLE["errors"][0]["message"]
        assert error.value.details == SAMPLE["errors"][0]["details"]
    assert backend.events == [] and not backend.connected


def test_driver_status_and_discovery():
    simulated = OpenOcdBackend(simulated=True).discover()
    assert simulated["probes"] == []
    (entry,) = simulated["drivers"]
    assert entry["backend"] == "openocd" and entry["state"] == "available" and entry["version"] == "0.12.0"
    missing = driver_status("C:/no/such/openocd.exe")
    expected = dict(SAMPLE["discover"]["missing_openocd"])
    expected["executable"] = "C:/no/such/openocd.exe"
    assert missing == expected
    assert find_executable("C:/no/such/openocd.exe") == ""
    assert OpenOcdBackend(simulated=True).targets() == ["nrf54l", "cortex_m"]


# --- Tcl ----------------------------------------------------------------------------------------------------


def test_tcl_words_lists_and_replies():
    assert tcl_word("") == '""'
    assert tcl_word('set x "a}b"; puts $x') == 'set\\ x\\ \\"a\\}b\\"\\;\\ puts\\ \\$x'
    request = wrap("flash banks")
    assert request.startswith(f'format "{REPLY_MARK}%d %s" [catch flash\\ banks __rpc_out]')
    assert tcl_split('{flash list} {flash bank} flash "a b" c\\ d {}') == [
        "flash list",
        "flash bank",
        "flash",
        "a b",
        "c d",
        "",
    ]
    assert tcl_split(tcl_join(["a b", "plain", "", "x}y{", "back\\slash"])) == [
        "a b",
        "plain",
        "",
        "x}y{",
        "back\\slash",
    ]
    assert parse_reply(f"{REPLY_MARK}0 one\\ntwo\\\\three") == (0, "one\ntwo\\three")
    assert parse_reply(f"{REPLY_MARK}2 boom") == (2, "boom")
    assert parse_reply("missing close-brace") == (1, "missing close-brace")
    assert md_values("0x20000000: 00000001 00000002 \n0x20000020: 00000003 ", 4) == [1, 2, 3]
    assert md_values("0x0017c000: 53 45 54 ", 1) == [0x53, 0x45, 0x54]


def test_tcl_replies_split_and_merged():
    listener = listen_socket("127.0.0.1", 0)
    port = listener.getsockname()[1]
    received: list[str] = []

    def serve() -> None:
        connection, _ = listener.accept()
        with connection:

            def request() -> None:
                data = b""
                while not data.endswith(b"\x1a"):
                    chunk = connection.recv(1)
                    if not chunk:
                        return
                    data += chunk
                received.append(data[:-1].decode())

            request()
            for byte in f"{REPLY_MARK}0 split reply\x1a".encode():
                connection.sendall(bytes([byte]))
                time.sleep(0.002)
            request()
            connection.sendall(f"{REPLY_MARK}0 first\x1a{REPLY_MARK}1 second\\nline\x1a".encode())
            request()  # Answered already, by the second half of the merged reply
            request()  # Never answered
            time.sleep(1.0)

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    client = TclClient.connect(port)
    try:
        assert parse_reply(client.request("one")) == (0, "split reply")
        assert parse_reply(client.request("two")) == (0, "first")
        assert parse_reply(client.request("three")) == (1, "second\nline")
        with pytest.raises(TimeoutError):
            client.request("four", timeout=0.3)
        assert client.closed
        with pytest.raises(ConnectionError):
            client.request("five")
        with pytest.raises(ToolError):
            TclClient.connect(port).request("bad\x1a")
    finally:
        client.close()
        listener.close()
        thread.join(3)
    assert received[:4] == ["one", "two", "three", "four"]


# --- start and stop -----------------------------------------------------------------------------------------


def test_connect_reports_the_contract(sim):
    backend = sim()
    config = connection()
    info = backend.connect(config)
    process = backend._process
    assert info["backend"] == "OpenOCD 0.12.0" and info["backend_id"] == "openocd"
    assert info["capabilities"] == SAMPLE["capabilities"]["openocd_nrf54l"]
    assert info["state"] == "RUNNING"  # Attaching does not halt.
    assert info["probe_key"] == f"cmsisdap:{SERIAL}" and info["transport_capabilities"] == ["swd"]
    assert {(region["name"], region["writable"], region["erasable"]) for region in info["regions"]} == {
        ("RRAM", False, False),
        ("UICR", False, False),
        ("RAM", True, False),
    }
    detail = info["openocd"]
    assert detail["commands"] == {"read": "read_memory", "write": "write_memory", "registers": "get_reg"}
    assert detail["flash_banks"] == [] and detail["gdb_port"] is None and detail["pid"] == process.pid
    assert (
        detail["interface"] == "interface/cmsis-dap.cfg"
        and detail["target_config"] == "target/nordic/nrf54l.cfg"
    )
    prefix = sim_program("normal")
    assert process.argv[: len(prefix)] == prefix
    assert process.argv[len(prefix) :] == command_line(
        [], config, parse_settings(config), None, detail["tcl_port"]
    )
    assert states(backend.events) == [("starting", "connect"), ("running", "ready")]
    starting = next(event for event in backend.events if event["event"] == "openocd_state")
    assert starting["pid"] == process.pid and starting["tcl_port"] == detail["tcl_port"]
    assert starting["time"].endswith("+00:00") and starting["executable"] == "openocd_sim"
    assert backend.held_probe() == ("cmsisdap", SERIAL)
    listening = f"Info : Listening on port {detail['tcl_port']} for tcl connections"
    assert wait_for(lambda: listening in output(backend.events))
    assert not any(line.startswith(REPLY_MARK.strip()) for line in output(backend.events))
    backend.disconnect()
    assert states(backend.events)[-2:] == [("stopping", "disconnect"), ("stopped", "disconnect")]
    assert process.stop_steps == ["shutdown"] and not process.alive and process.returncode == 0
    assert not backend.connected and backend.held_probe() is None
    backend.disconnect()  # Again: nothing to do
    assert len(states(backend.events)) == 4


def test_connect_in_halt_mode_halts(sim):
    backend = sim()
    assert backend.connect(connection(connect_mode="halt"))["state"] == "HALTED"


@pytest.mark.parametrize(
    ("scenario", "code", "line"),
    [
        ("no_probe", probes.NOT_FOUND, "Error: unable to find a matching CMSIS-DAP device"),
        ("busy", probes.BUSY, "Access denied"),
        ("target_fail", probes.TARGET_CONNECT_FAILED, "Error connecting DP"),
        ("no_target", probes.TARGET_CONNECT_FAILED, "Error connecting DP"),
    ],
)
def test_start_failures_are_classified(sim, scenario, code, line):
    backend = sim(scenario)
    with pytest.raises(ToolError) as error:
        backend.connect(connection())
    assert error.value.code == code
    details = error.value.details
    assert details["backend"] == "openocd" and details["probe_id"] == SERIAL
    assert any(line in text for text in details["output"])
    assert "exit_code" in details
    if scenario == "no_probe":
        assert str(error.value) == SAMPLE["openocd_start_failed"]["message"]
        assert details["exit_code"] == 1
        assert states(backend.events) == [("starting", "connect"), ("exited", "start_failed")]
    if scenario == "no_target":  # OpenOCD keeps running without a target; the backend stops it.
        assert states(backend.events)[-2:] == [("stopping", "start_failed"), ("stopped", "start_failed")]
    assert not backend.connected and backend._process is None


def test_wrong_serial_number_is_not_found(sim):
    backend = sim()
    with pytest.raises(ToolError) as error:
        backend.connect(connection(probe_id="OTHER-PROBE"))
    assert error.value.code == probes.NOT_FOUND


def test_start_timeout_ends_the_process(sim):
    backend = sim("hang")
    started = time.monotonic()
    with pytest.raises(ToolError) as error:
        backend.connect(connection(openocd={"startup_timeout_ms": 2000}))
    assert error.value.code == START_FAILED
    assert error.value.details["timeout_ms"] == 2000 and error.value.details["exit_code"] is not None
    assert time.monotonic() - started < 8
    assert states(backend.events) == [("starting", "connect"), ("exited", "start_failed")]
    pid = backend.events[0]["pid"]
    assert pid and wait_for(lambda: not pid_alive(pid))


def test_failures_classified_from_output():
    assert classify_start_failure(2, ["Error: something odd"]).code == START_FAILED
    assert "something odd" in str(classify_start_failure(2, ["Info : x", "Error: something odd"]))
    busy = classify_start_failure(
        1,
        [
            "Error: could not open device 0x0d28:0x0204: Resource busy",
            "Error: unable to find a matching CMSIS-DAP device",
        ],
    )
    assert busy.code == probes.BUSY
    gdb = classify_start_failure(
        1, ["Error: couldn't bind gdb to socket on port 3333: Address already in use"]
    )
    assert gdb.code == "GDB_PORT_IN_USE" and gdb.details["port"] == 3333
    tcl = classify_start_failure(
        1, ["Error: couldn't bind tcl to socket on port 6666: Address already in use"]
    )
    assert tcl.code == START_FAILED and tcl.details["reason"] == "tcl_port"


def test_unexpected_exit_reports_exited(sim):
    backend = sim()
    backend.connect(connection())
    process = backend._process
    with pytest.raises(OSError) as error:
        backend.console("sim_exit 3")
    assert backend.is_transport_error(error.value)
    assert wait_for(lambda: ("exited", "process_exit") in states(backend.events))
    exited = next(event for event in backend.events if event.get("state") == "exited")
    assert exited["exit_code"] == 3 and "Error: simulated exit 3" in exited["output"]
    assert exited["pid"] == process.pid
    assert not backend.connected and backend.held_probe() is None
    with pytest.raises(ToolError) as inactive:
        backend.console("version")
    assert inactive.value.code == "OPENOCD_NOT_ACTIVE" and inactive.value.details == {}
    with pytest.raises(OSError):
        backend.read(0x20000000, 4)
    count = len(states(backend.events))
    backend.disconnect()
    assert len(states(backend.events)) == count  # Already exited: no stopping or stopped


def test_shutdown_typed_in_the_console_counts_as_an_exit(sim):
    backend = sim()
    backend.connect(connection())
    # OpenOCD cuts the request short and ends: a transport error that names the exit.
    with pytest.raises(ConnectionError, match="退出码 0") as error:
        backend.console("shutdown")
    assert backend.is_transport_error(error.value)
    assert wait_for(lambda: ("exited", "process_exit") in states(backend.events))
    assert not backend.connected


def test_stop_escalates_when_shutdown_is_ignored(sim, monkeypatch):
    backend = sim("stubborn")
    backend.connect(connection())
    process = backend._process
    monkeypatch.setattr(process, "SHUTDOWN_WAIT", 0.3)
    monkeypatch.setattr(process, "TERMINATE_WAIT", 0.3)
    monkeypatch.setattr(process._proc, "terminate", lambda: None)  # As if terminating had no effect
    backend.disconnect()
    assert process.stop_steps == ["shutdown", "terminate", "kill"]
    assert not process.alive
    assert states(backend.events)[-2:] == [("stopping", "disconnect"), ("stopped", "disconnect")]


def test_output_batches_are_bounded(sim):
    backend = sim()
    backend.connect(connection())
    # Lines printed before the marker are delivered (or counted as dropped) by the time it arrives.
    backend.console("echo output-marker")
    assert wait_for(lambda: "output-marker" in output(backend.events))
    first = len(backend.events)
    backend.console("sim_flood 1500")

    def counted() -> int:
        batches = [event for event in backend.events[first:] if event["event"] == "openocd_output"]
        lines = sum(
            1 for event in batches for line in event["lines"] if "simulated output line" in line["text"]
        )
        return lines + sum(event["dropped"] for event in batches)

    assert wait_for(lambda: counted() >= 1500, timeout=15)
    time.sleep(0.3)
    batches = [event for event in backend.events[first:] if event["event"] == "openocd_output"]
    assert counted() == 1500
    assert all(len(event["lines"]) <= 200 for event in batches)
    numbers = [
        int(line["text"].rsplit(" ", 1)[1])
        for event in batches
        for line in event["lines"]
        if "simulated output" in line["text"]
    ]
    assert numbers == sorted(numbers) and numbers[-1] == 1499
    assert backend._process.output_tail(3)[-1] == "Info : simulated output line 1499"


@pytest.mark.skipif(sys.platform != "win32", reason="job objects are Windows only")
def test_openocd_ends_with_the_process_that_started_it():
    """The job object: killing the owner (the worker) takes the simulated OpenOCD with it."""
    import ctypes
    from ctypes import wintypes

    helper_code = (
        "import time\n"
        "from daplink_tools.backends.openocd_backend import sim_program\n"
        "from daplink_tools.backends.openocd_process import OpenOcdProcess, free_port\n"
        "port = free_port()\n"
        "process = OpenOcdProcess(sim_program('normal') + ['-c', f'tcl port {port}', '-c', 'gdb port disabled',"
        " '-c', 'telnet port disabled', '-c', 'init'])\n"
        "process.start(port, 20)\n"
        "print(process.pid, int(process.job_assigned), flush=True)\n"
        "time.sleep(120)\n"
    )
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
    kernel32.WaitForSingleObject.argtypes = (wintypes.HANDLE, wintypes.DWORD)
    kernel32.WaitForSingleObject.restype = wintypes.DWORD
    kernel32.TerminateProcess.argtypes = (wintypes.HANDLE, wintypes.UINT)
    kernel32.CloseHandle.argtypes = (wintypes.HANDLE,)
    helper = subprocess.Popen(
        [sys.executable, "-c", helper_code],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        creationflags=NO_WINDOW,
    )
    lines: queue.Queue = queue.Queue()
    threading.Thread(target=lambda: lines.put(helper.stdout.readline()), daemon=True).start()
    handle = None
    try:
        pid, assigned = map(int, lines.get(timeout=30).split())
        access = 0x00100000 | 0x1000 | 0x0001  # SYNCHRONIZE, PROCESS_QUERY_LIMITED_INFORMATION, TERMINATE
        handle = kernel32.OpenProcess(access, False, pid)
        assert handle and assigned == 1
        assert kernel32.WaitForSingleObject(handle, 0) != 0  # Running
        helper.kill()
        helper.wait(10)
        assert kernel32.WaitForSingleObject(handle, 10_000) == 0  # Ended with its owner
    finally:
        if helper.poll() is None:
            helper.kill()
            helper.wait(10)
        if handle:
            if kernel32.WaitForSingleObject(handle, 0) != 0:
                kernel32.TerminateProcess(handle, 1)
            kernel32.CloseHandle(handle)


# --- memory, registers, control and flash ---------------------------------------------------------------------


@pytest.mark.parametrize("scenario", ["normal", "legacy"])
def test_memory_registers_and_control(sim, scenario):
    backend = sim(scenario)
    info = backend.connect(connection())
    expected = {
        "normal": {"read": "read_memory", "write": "write_memory", "registers": "get_reg"},
        "legacy": {"read": "mdw", "write": "mww", "registers": "reg"},
    }[scenario]
    assert info["openocd"]["commands"] == expected
    assert info["capabilities"] == SAMPLE["capabilities"]["openocd_nrf54l"]
    assert backend.read(DEMO_SETTINGS_ADDRESS, len(DEMO_SETTINGS)) == DEMO_SETTINGS
    block = backend.read(0x20000000, 0x10000)  # Large: dump_image, or chunks of mdw
    assert len(block) == 0x10000 and block[:0x6C] == SAMPLE_DATA[:0x6C]  # 0x2000006C changes while running
    assert backend.read(0x20000001, 3) == SAMPLE_DATA[1:4]  # Unaligned: bytes
    pattern = bytes(range(256)) * 80
    backend.write_ram(0x20020000, pattern)  # Large: load_image, or batches of mww
    assert backend.read(0x20020000, len(pattern)) == pattern
    backend.write_ram(0x20021001, b"\x01\x02\x03")
    assert backend.read(0x20021000, 5) == bytes([pattern[0x1000], 1, 2, 3, pattern[0x1004]])
    state, data = backend.sample([(SAMPLE_TICK, 4), (0x20000000, 8)])
    assert state == "RUNNING" and data[1] == SAMPLE_DATA[:8] and len(data[0]) == 4
    with pytest.raises(ToolError) as error:
        backend.sample([(0x20000000, 4), (0xFFFFFF00, 4)])
    assert error.value.read_index == 1 and not backend.is_transport_error(error.value)
    assert backend.control("halt", "default") == {"action": "halt", "state": "HALTED"}
    names = ["r0", "r1", "sp", "pc", "xpsr", "msp_s", "psplim_s"]
    assert backend.read_core_registers(names) == [demo_fault.RUNNING["registers"][name] for name in names]
    assert backend.read_mmio(0xE000ED00, 32) == demo_fault.RUNNING["system"]["cpuid"]
    assert backend.read_mmio(0xE000ED02, 16) == demo_fault.RUNNING["system"]["cpuid"] >> 16
    assert backend.read_mmio(0xE000ED03, 8) == demo_fault.RUNNING["system"]["cpuid"] >> 24
    with pytest.raises(MmioFault):
        backend.read_mmio(0x50000000, 32)
    assert backend.core_info() == demo_fault.CORE
    assert backend.security_state() == "secure"
    assert backend.control("resume", "default")["state"] == "RUNNING"
    assert backend.control("resume", "default")["state"] == "RUNNING"  # Already running: not an error
    assert backend.control("reset_halt", "default")["state"] == "HALTED"
    assert backend.control("reset", "system")["state"] == "RUNNING"
    snapshot = diagnostics.take_snapshot(backend, {}, OperationContext())
    assert snapshot["core"]["name"] == "Cortex-M33" and snapshot["security_state"] == "secure"
    assert snapshot["state_before"] == "RUNNING" and snapshot["state_after"] == "RUNNING"
    with pytest.raises(ToolError):
        backend.program((Segment(0x1000, b"\x00" * 16),), True, OperationContext())
    with pytest.raises(ToolError):
        backend.erase_units(0, 4096)


@pytest.mark.parametrize("preserve", [False, True])
def test_sparse_segments_sharing_sectors_are_programmed_together(sim, preserve):
    backend = sim("flash_bank")
    backend.connect(connection())
    ctx = OperationContext()
    backend.program((Segment(0x1000, b"\x55" * 0x5000),), False, ctx)
    # The middle segment touches both neighbours' sectors. A separate sector must stay untouched.
    segments = (Segment(0x2010, b"C"), Segment(0x1010, b"A"), Segment(0x1FFF, b"BB"), Segment(0x5010, b"D"))
    backend.program(segments, preserve, ctx)
    for segment in segments:
        assert backend.read(segment.address, len(segment.data)) == segment.data
    assert backend.read(0x1000, 1) == (b"\x55" if preserve else b"\xff")
    assert backend.read(0x3000, 0x2000) == b"\x55" * 0x2000


def test_flash_bank_opens_programming_and_erasing(sim):
    backend = sim("flash_bank")
    info = backend.connect(connection())
    assert info["capabilities"] == SAMPLE["capabilities"]["openocd_with_flash_bank"]
    assert info["openocd"]["flash_banks"] == [
        {"index": 0, "name": "nrf54l.rram", "driver": "sim", "base": 0, "size": 0x17D000}
    ]
    rram = next(region for region in backend.regions() if region.name == "RRAM")
    assert rram.writable and rram.erasable and rram.blocksize == 4096
    events: list[dict] = []
    ctx = OperationContext(emit=events.append)
    backend.program((Segment(DEMO_SETTINGS_ADDRESS + 0x100, b"\xa5" * 0x40),), True, ctx)
    assert backend.read(DEMO_SETTINGS_ADDRESS, len(DEMO_SETTINGS)) == DEMO_SETTINGS  # Kept: preserve
    assert backend.read(DEMO_SETTINGS_ADDRESS + 0x100, 0x41) == b"\xa5" * 0x40 + b"\xff"
    assert events[-1] == {"event": "progress", "phase": "擦写", "value": 100}
    backend.program((Segment(DEMO_SETTINGS_ADDRESS + 0x100, b"\x5a" * 0x40),), False, ctx)
    assert backend.read(DEMO_SETTINGS_ADDRESS, 8) == b"\xff" * 8  # Sector erased: not preserved
    assert backend.erase_units(0x1001, 4096) == [
        EraseUnit(0x1000, 4096, "RRAM"),
        EraseUnit(0x2000, 4096, "RRAM"),
    ]
    backend.program((Segment(0x1000, b"\x11" * 0x2000),), False, ctx)
    backend.erase(backend.erase_units(0x1000, 4096), ctx)
    assert backend.read(0x1000, 4096) == b"\xff" * 4096 and backend.read(0x2000, 4) == b"\x11" * 4
    backend.erase_chip(ctx)
    assert backend.read(0x2000, 4) == b"\xff" * 4
    assert backend.control("resume", "default")["state"] == "RUNNING"


# --- console and GDB ------------------------------------------------------------------------------------------


def test_console_and_command_failures(sim):
    backend = sim()
    with pytest.raises(ToolError) as inactive:
        backend.console("version")
    assert inactive.value.code == "OPENOCD_NOT_ACTIVE"
    backend.connect(connection())
    result = backend.console("flash banks")
    expected = SAMPLE["openocd_command"]["request"] | {"code": 0, "output": ""}
    assert {key: result[key] for key in ("command", "code", "output")} == expected
    assert isinstance(result["elapsed_ms"], int)
    failed = backend.console("nosuch_command 1")
    assert failed["code"] == 1 and failed["output"] == 'invalid command name "nosuch_command"'
    assert backend.console('set x "a}b"; string length $x')["output"] == "3"
    assert backend.console("mdw 0x20000000 10")["output"].count("\n") == 1
    assert "0.12.0" in backend.console("version")["output"]
    for bad in ("", "x" * 4097, "version\x1a"):
        with pytest.raises(ToolError):
            backend.console(bad)
    with pytest.raises(ToolError) as error:
        backend._process.call("nosuch_command 1")
    assert error.value.code == COMMAND_FAILED
    assert error.value.details == {
        "command": "nosuch_command 1",
        "output": 'invalid command name "nosuch_command"',
    }
    assert backend.connected  # A failing command is not a lost connection.


def _gdb_session(port: int) -> socket.socket:
    client = socket.create_connection(("127.0.0.1", port), timeout=5)
    client.sendall(b"$?#3f")
    reply = b""
    while not reply.endswith(b"#b8"):  # "+$S05#b8"
        chunk = client.recv(64)
        assert chunk
        reply += chunk
    assert reply == b"+$S05#b8"
    return client


def test_gdb_port_restarts_openocd_and_tracks_clients(sim):
    backend = sim()
    backend.connect(connection())
    first_pid = backend._process.pid
    mark = len(backend.events)
    handle = backend.gdb_start(0, True)
    assert handle.port > 0 and handle.address == "127.0.0.1" and handle.alive()
    assert handle.clients() == [] and handle.sessions() == 0 and handle.error() == ""
    assert states(backend.events[mark:]) == [
        ("stopping", "gdb_start"),
        ("starting", "gdb_start"),
        ("running", "ready"),
    ]
    running = [event for event in backend.events[mark:] if event["event"] == "openocd_state"][-1]
    assert running["gdb_port"] == handle.port and running["pid"] != first_pid
    assert wait_for(lambda: not pid_alive(first_pid))
    assert backend.info()["openocd"]["gdb_port"] == handle.port
    assert backend.info()["state"] == "RUNNING"  # Restarted without halting or resetting
    with pytest.raises(ToolError) as again:
        backend.gdb_start(0, True)
    assert again.value.code == "GDB_ALREADY_RUNNING" and again.value.details == {"port": handle.port}
    client = _gdb_session(handle.port)
    try:
        assert wait_for(lambda: len(handle.clients()) == 1)
        assert handle.clients()[0]["peer"] is None and handle.sessions() == 1
    finally:
        client.close()
    assert wait_for(lambda: handle.clients() == [])
    assert handle.sessions() == 1
    mark = len(backend.events)
    handle.stop()
    assert states(backend.events[mark:]) == [
        ("stopping", "gdb_stop"),
        ("starting", "gdb_stop"),
        ("running", "ready"),
    ]
    assert not handle.alive() and handle.clients() == []
    assert backend.info()["openocd"]["gdb_port"] is None
    assert backend.read(DEMO_SETTINGS_ADDRESS, 8) == DEMO_SETTINGS[:8]
    handle.stop()  # Already stopped
    backend.gdb_stop()


def test_gdb_start_refusals(sim, monkeypatch):
    backend = sim()
    backend.connect(connection())
    pid = backend._process.pid
    with pytest.raises(ToolError) as remote:
        backend.gdb_start(3333, False)
    assert remote.value.code == "GDB_UNSUPPORTED"
    assert remote.value.details == SAMPLE["gdb_start"]["errors"][2]["details"]
    taken = listen_socket("127.0.0.1", 0)
    port = taken.getsockname()[1]
    try:
        with pytest.raises(ToolError) as busy:
            backend.gdb_start(port, True)
        assert busy.value.code == "GDB_PORT_IN_USE" and busy.value.details == {"port": port}
        assert backend._process.pid == pid  # Refused before restarting anything
        # Taken between the check and OpenOCD binding it: OpenOCD fails, the session comes back without it.
        monkeypatch.setattr(openocd_backend, "port_available", lambda port: True)
        with pytest.raises(ToolError) as late:
            backend.gdb_start(port, True)
        assert late.value.code == "GDB_PORT_IN_USE" and late.value.details["port"] == port
    finally:
        taken.close()
    assert backend.connected and backend.info()["openocd"]["gdb_port"] is None
    assert backend.read(DEMO_SETTINGS_ADDRESS, 8) == DEMO_SETTINGS[:8]


# --- the installed OpenOCD (noinit: no probe is opened) -------------------------------------------------------


@pytest.mark.skipif(not REAL_OPENOCD, reason="OpenOCD is not installed (or set DAPLINK_TEST_OPENOCD)")
def test_installed_openocd_without_init():
    version = executable_version(REAL_OPENOCD)
    assert version_tuple(version) >= MIN_VERSION
    assert find_executable(REAL_OPENOCD) == REAL_OPENOCD
    scripts = scripts_dir(REAL_OPENOCD)
    assert scripts and os.path.isfile(os.path.join(scripts, "interface", "cmsis-dap.cfg"))
    status = driver_status(REAL_OPENOCD)
    assert status["state"] == "available" and status["version"] == version
    batches: list[list[dict]] = []
    exits: list[int | None] = []
    port = free_port()
    argv = [REAL_OPENOCD, "-c", "bindto 127.0.0.1", "-c", f"tcl port {port}", "-c", "telnet port disabled"]
    argv += ["-c", "gdb port disabled", "-c", "noinit"]
    process = OpenOcdProcess(
        argv, on_output=lambda lines, dropped: batches.append(lines), on_exit=exits.append
    )
    process.start(port, 10)
    try:
        assert process.job_assigned == (sys.platform == "win32")
        assert re.search(rf"Open On-Chip Debugger\s+v?{re.escape(version)}", process.call("version"))
        assert process.call("gdb port") == "disabled"
        assert "flash banks" in tcl_split(process.call("info commands flash*"))
        assert "\n" in process.call("help shutdown")  # Multi-line results survive the one-line reply
        assert process.console("nosuch_command 1") == (1, 'invalid command name "nosuch_command"')
        assert process.console('set x "a}b"; string length $x') == (0, "3")
        with pytest.raises(ToolError) as error:
            process.call("nosuch_command")
        assert error.value.code == COMMAND_FAILED
    finally:
        process.stop()
    assert process.stop_steps == ["shutdown"] and process.returncode == 0 and exits == []
    lines = [line["text"] for batch in batches for line in batch]
    assert f"Info : Listening on port {port} for tcl connections" in lines
    assert not any(line.startswith(REPLY_MARK.strip()) for line in lines)
    # shutdown from the console ends OpenOCD like an unexpected exit.
    port = free_port()
    argv[4] = f"tcl port {port}"
    process = OpenOcdProcess(argv, on_exit=exits.append)
    process.start(port, 10)
    try:
        with pytest.raises(ConnectionError, match="退出码 0"):
            process.console("shutdown")  # An empty reply without the mark, then the process ends
        assert wait_for(lambda: exits == [0])
    finally:
        process.stop()
    assert not process.alive


def test_frozen_program_uses_the_hidden_flag(monkeypatch):
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    assert sim_program("busy") == [sys.executable, "--openocd-sim", "--sim-scenario", "busy"]
    monkeypatch.delattr(sys, "frozen")
    assert sim_program()[1:4] == ["-m", "daplink_tools.backends.openocd_sim", "--sim-scenario"]
