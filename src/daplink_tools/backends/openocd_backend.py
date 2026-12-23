"""The OpenOCD backend: the Backend interface over an OpenOCD process and its Tcl port (docs/debug-api.md).

The tool starts its own OpenOCD for the chosen CMSIS-DAP probe, talks to it only over the Tcl port and
stops it on disconnect; it never looks for or ends other OpenOCD processes. Memory, registers and control
use whichever commands this OpenOCD offers. Flash is written only through OpenOCD's own flash banks, so a
target configuration without one (OpenOCD 0.12.0's nrf54l.cfg) offers no programming or erasing. The
memory map comes from pyOCD's definition of the same target, read without opening a pyOCD session.

Simulation (``simulated=True``) runs backends/openocd_sim.py in place of OpenOCD, with the same command
line. No Qt imports.
"""

from __future__ import annotations

import os
import re
import struct
import sys
import tempfile
import threading
import time
from dataclasses import dataclass
from typing import Callable

from daplink_tools.backends.demo_gdb import utc_timestamp
from daplink_tools.backends.openocd_process import (
    COMMAND_FAILED,
    GDB_PORT_IN_USE,
    MIN_VERSION,
    TAIL_LINES,
    VERSION_PATTERN,
    OpenOcdProcess,
    executable_version,
    find_executable,
    free_port,
    port_available,
    scripts_dir,
    target_failure,
    tcl_split,
    tcl_word,
    version_tuple,
)
from daplink_tools.core.diagnostics import MmioFault
from daplink_tools.core.errors import ToolError
from daplink_tools.core.models import (
    ConnectionConfig,
    EraseUnit,
    OperationContext,
    Region,
    Segment,
)
from daplink_tools.core.probes import (
    AMBIGUOUS,
    DRIVER_UNAVAILABLE,
    TARGET_CONNECT_FAILED,
    TYPE_UNSUPPORTED,
    details,
    probe_key,
    type_name,
)

BACKEND = "openocd"
CONFIG_INVALID = "OPENOCD_CONFIG_INVALID"
NOT_ACTIVE = "OPENOCD_NOT_ACTIVE"
GDB_UNSUPPORTED = "GDB_UNSUPPORTED"
GDB_ALREADY_RUNNING = "GDB_ALREADY_RUNNING"
DEFAULT_INTERFACE = "interface/cmsis-dap.cfg"
TARGET_CONFIGS = (("nrf54l", "target/nordic/nrf54l.cfg"),)  # Target name prefix → OpenOCD target config
MAX_COMMANDS, MAX_COMMAND_LENGTH, MAX_CONSOLE_LENGTH = 32, 512, 4096
STARTUP_TIMEOUT_MS = 10_000
SIM_EXECUTABLE = "openocd_sim"
SIM_VERSION = "0.12.0"
COMMAND_TIMEOUT, CONSOLE_TIMEOUT = 10.0, 60.0
CHUNK = 4096  # Bytes per read_memory / write_memory (or md* / mw*) request
IMAGE_THRESHOLD = 16 * 1024  # Larger blocks go through dump_image / load_image and a file
CAPABILITY_ORDER = (
    "program",
    "verify",
    "read",
    "write",
    "erase_range",
    "erase_all",
    "control",
    "rtt",
    "watch",
    "core_snapshot",
    "read_mmio",
    "backup",
    "restore",
    "compare",
    "multi_image",
    "gdb",
    "console",
)
FLASH_CAPABILITIES = {"program", "verify", "erase_range", "erase_all", "restore", "multi_image"}
MEMORY_CAPABILITIES = {"read", "write", "rtt", "watch", "read_mmio", "backup", "compare"}
STATES = {"running": "RUNNING", "halted": "HALTED", "reset": "RESET", "debug-running": "RUNNING"}
REGISTER_NAMES = {"xpsr": "xPSR"}  # pyOCD name → OpenOCD name where they differ
REGISTER_NAME = re.compile(r"^[A-Za-z][A-Za-z0-9_]*$")
# Probe serial numbers go into a Tcl command line: whitespace, quotes, brackets, braces, $, ; and
# backslashes would change its meaning.
UNSAFE_SERIAL = re.compile(r'[\s{}\[\]\\"$;]|[\x00-\x1f\x7f]')
UNSAFE_PATH = re.compile(r'[{}\[\]"$;]|[\x00-\x1f]')
FLASH_BANK = re.compile(
    r"#\s*(\d+)\s*:\s*(\S+)\s+\((\S+)\)\s+at\s+(0x[0-9a-fA-F]+),\s*size\s+(0x[0-9a-fA-F]+)"
)
GDB_ACCEPTED, GDB_DROPPED = "accepting 'gdb' connection", "dropped 'gdb' connection"
# Cortex-M cores by CPUID part number (Arm as implementer): name and architecture as pyOCD reports them.
CORES = {
    0xC20: ("Cortex-M0", "ARMv6-M"),
    0xC21: ("Cortex-M1", "ARMv6-M"),
    0xC60: ("Cortex-M0+", "ARMv6-M"),
    0xC23: ("Cortex-M3", "ARMv7-M"),
    0xC24: ("Cortex-M4", "ARMv7-M"),
    0xC27: ("Cortex-M7", "ARMv7-M"),
    0xD20: ("Cortex-M23", "ARMv8-M Baseline"),
    0xD21: ("Cortex-M33", "ARMv8-M Mainline"),
    0xD31: ("Cortex-M35P", "ARMv8-M Mainline"),
    0xD22: ("Cortex-M55", "ARMv8.1-M Mainline"),
    0xD23: ("Cortex-M85", "ARMv8.1-M Mainline"),
    0xD24: ("Cortex-M52", "ARMv8.1-M Mainline"),
}
CPUID, ID_PFR1, DSCSR, FPCCR, MVFR0 = 0xE000ED00, 0xE000ED44, 0xE000EE08, 0xE000EF34, 0xE000EF40


# --- configuration --------------------------------------------------------------------------------------


@dataclass(frozen=True)
class OpenOcdSettings:
    """The ``openocd`` object of a connection, checked; ``target_config`` already looked up."""

    executable: str = ""
    interface: str = DEFAULT_INTERFACE
    target_config: str = ""
    commands: tuple[str, ...] = ()
    startup_timeout_ms: int = STARTUP_TIMEOUT_MS


def _invalid(message: str, field: str, value) -> ToolError:
    return ToolError(message, code=CONFIG_INVALID, details={"field": field, "value": value})


def default_target_config(target: str) -> str:
    name = (target or "").strip().lower()
    return next((config for prefix, config in TARGET_CONFIGS if name.startswith(prefix)), "")


def check_config(config: ConnectionConfig) -> None:
    """Refuse what the OpenOCD backend cannot do, before anything is started."""
    if config.probe_type != "cmsisdap":
        raise ToolError(
            "OpenOCD 后端本期只支持 CMSIS-DAP",
            code=TYPE_UNSUPPORTED,
            details=details(config.probe_type, config.probe_id, backend=BACKEND),
        )
    if config.connect_mode not in ("attach", "halt"):
        raise _invalid("OpenOCD 后端只支持附加和暂停两种连接方式", "connect_mode", config.connect_mode)
    if config.reset_type not in ("default", "system"):
        raise _invalid("OpenOCD 后端只支持默认复位和系统复位", "reset_type", config.reset_type)
    if config.pack:
        raise _invalid("OpenOCD 后端不使用 CMSIS-Pack，请清空 Pack 路径", "pack", config.pack)
    if not config.probe_id or UNSAFE_SERIAL.search(config.probe_id):
        raise _invalid(
            "探针序列号含有空白、引号、括号、反斜杠等字符，不能交给 OpenOCD", "probe_id", config.probe_id
        )


def _config_file(value, field: str, scripts: str | None) -> str:
    """A configuration file: an absolute path that exists, or a path inside the script folder."""
    if not isinstance(value, str) or not value.strip():
        raise _invalid("配置文件路径无效", field, value)
    value = value.strip()
    if UNSAFE_PATH.search(value):
        raise _invalid("配置文件路径含有 OpenOCD 无法使用的字符", field, value)
    if os.path.isabs(value) or re.match(r"^[A-Za-z]:", value):
        if not os.path.isfile(value):
            raise _invalid(f"配置文件不存在：{value}", field, value)
        return value.replace("\\", "/")
    parts = [part for part in re.split(r"[\\/]+", value) if part not in ("", ".")]
    if not parts or ".." in parts:
        raise _invalid("配置文件须在 OpenOCD 的脚本目录之内，路径不能含有 ..", field, value)
    relative = "/".join(parts)
    if scripts and not os.path.isfile(os.path.join(scripts, *parts)):
        raise _invalid(f"OpenOCD 的脚本目录中没有 {relative}", field, value)
    return relative


def parse_settings(config: ConnectionConfig, scripts: str | None = None) -> OpenOcdSettings:
    raw = config.openocd or {}
    executable = raw.get("executable") or ""
    if not isinstance(executable, str):
        raise _invalid("OpenOCD 程序位置无效", "openocd.executable", executable)
    interface = _config_file(raw.get("interface") or DEFAULT_INTERFACE, "openocd.interface", scripts)
    target_config = raw.get("target_config") or default_target_config(config.target)
    if not target_config:
        raise _invalid(
            f"目标 {config.target} 没有对应的 OpenOCD 目标配置，请在本机设置中填写",
            "openocd.target_config",
            "",
        )
    target_config = _config_file(target_config, "openocd.target_config", scripts)
    commands = raw.get("commands") or []
    if (
        not isinstance(commands, (list, tuple))
        or len(commands) > MAX_COMMANDS
        or any(
            not isinstance(item, str) or len(item) > MAX_COMMAND_LENGTH or "\x00" in item for item in commands
        )
    ):
        raise _invalid(
            f"额外命令最多 {MAX_COMMANDS} 条，每条最多 {MAX_COMMAND_LENGTH} 个字符",
            "openocd.commands",
            commands,
        )
    timeout = raw.get("startup_timeout_ms", STARTUP_TIMEOUT_MS)
    if isinstance(timeout, bool) or not isinstance(timeout, int) or not 2000 <= timeout <= 60000:
        raise _invalid("启动超时须在 2000 到 60000 毫秒之间", "openocd.startup_timeout_ms", timeout)
    return OpenOcdSettings(
        executable.strip(),
        interface,
        target_config,
        tuple(item for item in commands if item.strip()),
        timeout,
    )


def command_line(
    program: list[str],
    config: ConnectionConfig,
    settings: OpenOcdSettings,
    scripts: str | None,
    tcl_port: int,
    gdb_port: int | None = None,
) -> list[str]:
    """The OpenOCD command line of docs/debug-api.md#启动命令; ``program`` is the executable (or the
    simulator's interpreter and arguments)."""
    argv = list(program)
    if scripts:
        argv += ["-s", scripts]
    argv += [
        "-f",
        settings.interface,
        "-c",
        f"adapter serial {config.probe_id}",
        "-c",
        f"adapter speed {max(1, config.frequency // 1000)}",
        "-f",
        settings.target_config,
    ]
    for command in settings.commands:
        argv += ["-c", command]
    argv += [
        "-c",
        "bindto 127.0.0.1",
        "-c",
        f"tcl port {tcl_port}",
        "-c",
        "telnet port disabled",
        "-c",
        f"gdb port {gdb_port}" if gdb_port else "gdb port disabled",
        "-c",
        "init",
    ]
    return argv


def sim_program(scenario: str = "normal") -> list[str]:
    """How to start the simulated OpenOCD: the hidden flag of a packaged program, else the module."""
    if getattr(sys, "frozen", False):
        return [sys.executable, "--openocd-sim", "--sim-scenario", scenario]
    return [sys.executable, "-m", "daplink_tools.backends.openocd_sim", "--sim-scenario", scenario]


def driver_status(executable: str = "", *, simulated: bool = False) -> dict:
    """The OpenOCD entry of discovery's ``drivers`` (docs/debug-api.md#身份与发现)."""
    entry = {
        "backend": BACKEND,
        "probe_type": "cmsisdap",
        "state": "available",
        "code": None,
        "message": "",
        "version": None,
        "executable": "",
    }
    if simulated:
        entry.update(version=SIM_VERSION, executable=SIM_EXECUTABLE, simulated=True)
        return entry
    path = find_executable(executable)
    if not path:
        entry.update(state="missing_dependency", code=DRIVER_UNAVAILABLE, message="找不到 OpenOCD 程序")
        entry["executable"] = executable or ""
        return entry
    entry["executable"] = path
    try:
        version = executable_version(path)
    except ToolError as exc:
        entry.update(state="load_failed", code=DRIVER_UNAVAILABLE, message=str(exc))
        return entry
    entry["version"] = version
    if version_tuple(version) < MIN_VERSION:
        entry.update(
            state="unsupported",
            code=DRIVER_UNAVAILABLE,
            message=f"OpenOCD {version} 版本过低，需要 0.12.0 或更新的版本",
        )
    return entry


def target_regions(target: str) -> list[Region]:
    """The memory map of pyOCD's built-in definition of ``target``, read without opening a session.

    Flash regions are marked writable and erasable as the definition says; whether OpenOCD can write them
    is decided separately (its flash banks). Empty when pyOCD has no such target.
    """
    try:
        from pyocd.target import TARGET
    except Exception:
        return []
    definition = TARGET.get((target or "").strip().lower())
    memory_map = getattr(definition, "MEMORY_MAP", None)
    if memory_map is None:
        return []
    from daplink_tools.backends.pyocd_backend import NRF54L_REGION_NAMES

    names = NRF54L_REGION_NAMES if target.strip().lower().startswith("nrf54l") else {}
    regions = []
    for region in memory_map.regions:
        if getattr(region, "alias", None) is not None:
            continue
        if region.is_flash:
            erasable = bool(region.is_erasable)
            regions.append(
                Region(
                    names.get(region.start, region.name),
                    region.start,
                    region.length,
                    "flash",
                    bool(region.is_readable),
                    erasable,
                    erasable,
                    int(region.blocksize or 0),
                )
            )
        else:
            kind = "ram" if region.is_ram else "device"
            regions.append(
                Region(
                    region.name,
                    region.start,
                    region.length,
                    kind,
                    bool(region.is_readable),
                    bool(region.is_writable),
                )
            )
    return regions


def flash_banks(text: str) -> list[dict]:
    """The banks of OpenOCD's ``flash banks`` output."""
    banks = []
    for line in text.splitlines():
        match = FLASH_BANK.search(line)
        if match:
            index, name, driver, base, size = match.groups()
            banks.append(
                {
                    "index": int(index),
                    "name": name,
                    "driver": driver,
                    "base": int(base, 16),
                    "size": int(size, 16),
                }
            )
    return banks


def md_values(text: str, size: int) -> list[int]:
    """The values of an ``mdw`` / ``mdh`` / ``mdb`` listing (``0x20000000: 00000001 00000002``)."""
    values = []
    for line in text.splitlines():
        if ":" not in line:
            continue
        for token in line.split(":", 1)[1].split():
            if len(token) == size * 2 and re.fullmatch(r"[0-9a-fA-F]+", token):
                values.append(int(token, 16))
    return values


# --- the GDB port ---------------------------------------------------------------------------------------


class OpenOcdGdbHandle:
    """The GDB port of the running OpenOCD, with the members of demo_gdb.MiniGdbServer.

    Clients are known only from OpenOCD's log lines, which name no peer address.
    """

    address = "127.0.0.1"

    def __init__(self, backend: OpenOcdBackend, port: int):
        self._backend, self.port = backend, port

    def start(self) -> None:
        pass  # OpenOCD already listens.

    def clients(self) -> list[dict]:
        return self._backend._gdb_clients(self.port)

    def sessions(self) -> int:
        return self._backend._gdb_sessions(self.port)

    def alive(self) -> bool:
        return self._backend._gdb_port == self.port and self._backend.connected

    def error(self) -> str:
        return self._backend._gdb_error if self._backend._gdb_port == self.port else ""

    def stop(self) -> None:
        if self._backend._gdb_port == self.port and self._backend.connected:
            self._backend.gdb_stop()

    def abandon(self) -> None:
        """The connection ends next and OpenOCD with it: closing the port alone would restart it."""


# --- the backend ----------------------------------------------------------------------------------------


class OpenOcdBackend:
    """Owns one OpenOCD process. Only the worker's operation thread calls this adapter.

    ``emit`` receives ``openocd_state`` and ``openocd_output`` events, also from OpenOCD's output thread.
    """

    def __init__(
        self,
        emit: Callable[[dict], None] | None = None,
        *,
        simulated: bool = False,
        sim_scenario: str = "normal",
    ):
        self.emit = emit or (lambda event: None)
        self.simulated = simulated
        self.sim_scenario = sim_scenario
        self.config: ConnectionConfig | None = None
        self.probe_description = ""  # Set from discovery by whoever creates the connection
        self.probe_discovery: Callable[[], dict] | None = None  # Provided by the worker's router.
        self._settings: OpenOcdSettings | None = None
        self._program: list[str] = []
        self._executable = ""
        self._scripts: str | None = None
        self._version = ""
        self._process: OpenOcdProcess | None = None
        self._generation = 0
        self._exited = False
        self._tcl_port: int | None = None
        self._gdb_port: int | None = None
        self._gdb_error = ""
        self._guard = threading.Lock()
        self._clients: list[dict] = []
        self._sessions = 0
        self._commands: dict[str, str | None] = {}
        self._images = (False, False)  # dump_image, load_image
        self._banks: list[dict] = []
        self._regions: list[Region] = []
        self._core: dict | None = None
        self._temp: tempfile.TemporaryDirectory | None = None
        self._files = 0

    # --- identity ------------------------------------------------------------------------------------

    @property
    def connected(self) -> bool:
        return (
            self.config is not None and self._process is not None and self._process.alive and not self._exited
        )

    def discover(self, executable: str = "") -> dict:
        """OpenOCD finds no probes itself (the existing drivers list them); this is its driver entry."""
        return {"probes": [], "drivers": [driver_status(executable, simulated=self.simulated)]}

    def targets(self) -> list[str]:
        if self.simulated:
            return ["nrf54l", "cortex_m"]
        try:
            from pyocd.target import TARGET
        except Exception:
            return [prefix for prefix, _ in TARGET_CONFIGS]
        return sorted(TARGET)

    def held_probe(self) -> tuple[str, str] | None:
        """(probe type, serial number) of the probe this backend's OpenOCD holds open, if any."""
        if self.config is not None and self._process is not None and self._process.alive:
            return self.config.probe_type, self.config.probe_id
        return None

    @staticmethod
    def is_transport_error(error: Exception) -> bool:
        return isinstance(error, OSError)  # The Tcl connection or the process is gone.

    # --- connect -------------------------------------------------------------------------------------

    def connect(self, config: ConnectionConfig) -> dict:
        self.disconnect()
        check_config(config)
        if self.simulated:
            program, executable, scripts, version = (
                sim_program(self.sim_scenario),
                SIM_EXECUTABLE,
                None,
                SIM_VERSION,
            )
        else:
            raw = (config.openocd or {}).get("executable") or ""
            executable = find_executable(raw if isinstance(raw, str) else "")
            if not executable:
                raise ToolError(
                    "找不到 OpenOCD 程序。请安装 OpenOCD 0.12.0 或更新的版本，或在本机设置中指定 openocd.exe 的位置。",
                    code=DRIVER_UNAVAILABLE,
                    details=details(
                        config.probe_type, config.probe_id, backend=BACKEND, driver_state="missing_dependency"
                    ),
                )
            try:
                version = executable_version(executable)
            except ToolError as exc:
                exc.details = {**details(config.probe_type, config.probe_id, backend=BACKEND), **exc.details}
                raise
            if version_tuple(version) < MIN_VERSION:
                raise ToolError(
                    f"OpenOCD {version} 版本过低，需要 0.12.0 或更新的版本",
                    code=DRIVER_UNAVAILABLE,
                    details=details(
                        config.probe_type,
                        config.probe_id,
                        backend=BACKEND,
                        driver_state="unsupported",
                        version=version,
                    ),
                )
            program, scripts = [executable], scripts_dir(executable)
        settings = parse_settings(config, scripts)
        self.config, self._settings, self._program = config, settings, program
        self._executable, self._scripts, self._version = executable, scripts, version
        self._temp = tempfile.TemporaryDirectory(prefix="daplink-openocd-")
        try:
            self._launch(None, "connect")
            if config.connect_mode == "halt":
                self._call("halt")
            return self.info()
        except BaseException:
            self._shutdown("start_failed")
            raise

    def _check_probe(self) -> None:
        # OpenOCD can see probes invisible to pyOCD, but must not pick among known
        # duplicates. Check after the previous process lets go, including GDB restarts.
        if self.probe_discovery is None:
            return
        config = self.config
        matches = [
            p
            for p in self.probe_discovery()["probes"]
            if p.get("probe_type") == config.probe_type and p.get("serial_number") == config.probe_id
        ]
        if len(matches) > 1 or any(
            p.get("unavailable_code") == AMBIGUOUS or p.get("instance_count", 1) > 1 for p in matches
        ):
            raise ToolError(
                f"发现多台序列号为 {config.probe_id} 的 CMSIS-DAP 探针，无法确定连接哪一台。",
                code=AMBIGUOUS,
                details=details(config.probe_type, config.probe_id, backend=BACKEND),
            )

    def _launch(self, gdb_port: int | None, reason: str) -> None:
        """Start OpenOCD and learn what it offers; ``openocd_state`` starting → running."""
        self._check_probe()
        for attempt in range(2):  # A Tcl port taken between choosing and binding gets one more try.
            tcl_port = free_port()
            self._generation += 1
            generation = self._generation
            argv = command_line(self._program, self.config, self._settings, self._scripts, tcl_port, gdb_port)
            process = OpenOcdProcess(
                argv,
                on_output=self._output,
                on_exit=lambda code, generation=generation: self._process_exited(generation, code),
                on_line=lambda text, generation=generation: self._line(generation, text),
                on_spawn=lambda pid: self._state("starting", reason, pid=pid),
                cwd=self._temp.name if self._temp is not None else None,
            )
            self._process, self._exited = process, False
            self._tcl_port, self._gdb_port, self._gdb_error = tcl_port, gdb_port, ""
            with self._guard:
                self._clients, self._sessions = [], 0
            try:
                process.start(tcl_port, self._settings.startup_timeout_ms / 1000)
            except ToolError as exc:
                self._process = None
                self._state(
                    "exited",
                    "start_failed",
                    pid=process.pid,
                    exit_code=process.returncode,
                    output=exc.details.get("output"),
                )
                if exc.details.get("reason") == "tcl_port" and attempt == 0:
                    continue
                exc.details = {
                    **details(self.config.probe_type, self.config.probe_id, backend=BACKEND),
                    **exc.details,
                }
                raise
            try:
                self._inspect()
            except BaseException:
                self._state("stopping", "start_failed")
                process.stop()
                self._state("stopped", "start_failed", exit_code=process.returncode)
                self._process = None
                raise
            self._state("running", "ready")
            return

    def _inspect(self) -> None:
        """Version, available commands, flash banks and the memory map of the OpenOCD just started."""
        match = VERSION_PATTERN.search(self._call("version"))
        if match:
            self._version = match.group(1)
        names = set(tcl_split(self._call("info commands")))
        self._commands = {
            "read": "read_memory" if "read_memory" in names else ("mdw" if {"mdw", "mdb"} <= names else None),
            "write": "write_memory"
            if "write_memory" in names
            else ("mww" if {"mww", "mwb"} <= names else None),
            "registers": "get_reg" if "get_reg" in names else ("reg" if "reg" in names else None),
            "mdh": "mdh" if "mdh" in names else None,
        }
        self._images = ("dump_image" in names, "load_image" in names)
        try:
            self._banks = flash_banks(self._call("flash banks"))
        except ToolError:
            self._banks = []
        self._regions = self._memory_map()
        self._core = None
        if self._target_state() == "UNKNOWN":
            # OpenOCD keeps running when the target does not answer; its log says why.
            deadline = time.monotonic() + 0.5
            while True:
                line = target_failure(self._process.output_tail(TAIL_LINES))
                if line or time.monotonic() >= deadline:
                    break
                time.sleep(0.05)
            if line:
                raise ToolError(
                    f"OpenOCD 无法连接目标：{line}\n请依次检查：SWDIO / SWCLK / GND 接线和目标供电；降低 SWD 时钟后重试。",
                    code=TARGET_CONNECT_FAILED,
                    details=details(
                        self.config.probe_type,
                        self.config.probe_id,
                        backend=BACKEND,
                        exit_code=None,
                        output=self._process.output_tail(TAIL_LINES),
                    ),
                )

    def _memory_map(self) -> list[Region]:
        if self.simulated:
            from daplink_tools.backends.demo import DemoBackend

            base = DemoBackend().regions()
        else:
            base = target_regions(self.config.target)
        regions = []
        for region in base:
            if region.kind == "flash":
                covered = region.erasable and any(
                    bank["base"] <= region.start and region.end <= bank["base"] + bank["size"]
                    for bank in self._banks
                )
                region = Region(
                    region.name,
                    region.start,
                    region.length,
                    "flash",
                    region.readable,
                    covered,
                    covered,
                    region.blocksize,
                )
            regions.append(region)
        return regions

    # --- disconnect ----------------------------------------------------------------------------------

    def disconnect(self) -> None:
        self._shutdown("disconnect")

    def _shutdown(self, reason: str) -> None:
        process = self._process
        if process is not None:
            if process.alive and not self._exited:
                self._state("stopping", reason)
                process.stop()
                self._state("stopped", reason, exit_code=process.returncode)
            else:
                process.stop()
        self._process = None
        self.config = None
        self._gdb_port = None
        with self._guard:
            self._clients = []
        self._regions, self._banks, self._commands, self._core = [], [], {}, None
        if self._temp is not None:
            try:
                self._temp.cleanup()
            except OSError:
                pass
            self._temp = None

    # --- events --------------------------------------------------------------------------------------

    def _state(self, state: str, reason: str, *, pid=None, exit_code=None, output=None) -> None:
        process = self._process
        self.emit(
            {
                "event": "openocd_state",
                "state": state,
                "pid": pid if pid is not None else (process.pid if process is not None else None),
                "version": self._version or None,
                "executable": self._executable,
                "tcl_port": self._tcl_port,
                "gdb_port": self._gdb_port,
                "exit_code": exit_code,
                "reason": reason,
                "output": list(output or []),
                "time": utc_timestamp(),
            }
        )

    def _output(self, lines: list[dict], dropped: int) -> None:
        self.emit({"event": "openocd_output", "lines": lines, "dropped": dropped})

    def _line(self, generation: int, text: str) -> None:
        if generation != self._generation:
            return
        with self._guard:
            if GDB_ACCEPTED in text:
                self._clients.append({"peer": None, "since": utc_timestamp()})
                self._sessions += 1
            elif GDB_DROPPED in text and self._clients:
                self._clients.pop(0)

    def _process_exited(self, generation: int, code: int | None) -> None:
        if generation != self._generation:
            return
        self._exited = True
        process = self._process
        if self._gdb_port is not None:
            self._gdb_error = f"OpenOCD 进程已退出（退出码 {code}）"
        with self._guard:
            self._clients = []
        self._state(
            "exited",
            "process_exit",
            pid=process.pid if process is not None else None,
            exit_code=code,
            output=process.output_tail(TAIL_LINES) if process is not None else [],
        )

    # --- commands ------------------------------------------------------------------------------------

    def _require(self) -> OpenOcdProcess:
        process = self._process
        if self.config is None or process is None:
            raise ToolError("请先连接探针和目标芯片")
        if self._exited or not process.alive:
            raise ConnectionError(f"OpenOCD 进程已退出（退出码 {process.returncode}）")
        return process

    def _call(self, command: str, timeout: float = COMMAND_TIMEOUT) -> str:
        return self._require().call(command, timeout)

    def _target_state(self) -> str:
        state = self._call("[target current] curstate").strip()
        return STATES.get(state, state.upper() or "UNKNOWN")

    def console(self, command: str) -> dict:
        """One command typed by the operator: ``{"command", "code", "output", "elapsed_ms"}``; a failing
        command is a normal result with code 1."""
        if not isinstance(command, str) or not command.strip():
            raise ToolError("请输入 OpenOCD 命令")
        if len(command) > MAX_CONSOLE_LENGTH:
            raise ToolError(f"命令最多 {MAX_CONSOLE_LENGTH} 个字符")
        if "\x1a" in command or "\x00" in command:
            raise ToolError("命令含有不能发送给 OpenOCD 的控制字符")
        if not self.connected:
            raise ToolError("当前没有通过 OpenOCD 连接", code=NOT_ACTIVE)
        started = time.monotonic()
        code, output = self._require().console(command, CONSOLE_TIMEOUT)
        elapsed = int((time.monotonic() - started) * 1000)
        return {"command": command, "code": code, "output": output, "elapsed_ms": elapsed}

    # --- information ---------------------------------------------------------------------------------

    def info(self) -> dict:
        process = self._require()
        config = self.config
        return {
            "backend": f"OpenOCD {self._version}",
            "backend_id": BACKEND,
            "target": config.target,
            "probe_type": config.probe_type,
            "probe_id": config.probe_id,
            "probe_key": probe_key(config.probe_type, config.probe_id),
            "probe": self.probe_description or type_name(config.probe_type),
            "frequency": config.frequency,
            "actual_frequency": None,
            "transport_capabilities": ["swd"],
            "connect_mode": config.connect_mode,
            "reset_type": config.reset_type,
            "state": self._target_state(),
            "regions": [region.to_dict() for region in self._regions],
            "capabilities": self.capabilities(),
            "svd": None,
            "openocd": {
                "executable": self._executable,
                "version": self._version,
                "pid": process.pid,
                "tcl_port": self._tcl_port,
                "gdb_port": self._gdb_port,
                "interface": self._settings.interface,
                "target_config": self._settings.target_config,
                "flash_banks": [dict(bank) for bank in self._banks],
                "commands": {key: self._commands.get(key) for key in ("read", "write", "registers")},
                "simulated": self.simulated,
            },
        }

    def capabilities(self) -> list[str]:
        available = {"control", "gdb", "console"}
        if self._regions and self._commands.get("read") and self._commands.get("write"):
            available |= MEMORY_CAPABILITIES
            if self._commands.get("registers"):
                available.add("core_snapshot")
            if any(region.kind == "flash" and region.erasable for region in self._regions):
                available |= FLASH_CAPABILITIES
        return [name for name in CAPABILITY_ORDER if name in available]

    def regions(self) -> list[Region]:
        return self._regions

    def _region_at(self, address: int) -> Region | None:
        return next((region for region in self._regions if region.start <= address < region.end), None)

    def erase_units(self, address: int, length: int) -> list[EraseUnit]:
        units, end = [], address + length
        while address < end:
            region = self._region_at(address)
            if region is None or region.kind != "flash" or not region.erasable or region.blocksize <= 0:
                raise ToolError(f"0x{address:08X} 不在 OpenOCD flash bank 覆盖的可擦除 Flash 区域内")
            base = region.start + (address - region.start) // region.blocksize * region.blocksize
            if base + region.blocksize > region.end:
                raise ToolError(f"0x{base:08X} 的擦除块跨越 Flash 区域边界，已阻止擦写")
            units.append(EraseUnit(base, region.blocksize, region.name))
            address = base + region.blocksize
        return units

    # --- memory --------------------------------------------------------------------------------------

    def _command(self, kind: str) -> str:
        self._require()
        command = self._commands.get(kind)
        if command is None:
            what = {"read": "读内存", "write": "写内存", "registers": "读寄存器"}[kind]
            raise ToolError(f"当前 OpenOCD 没有可用的{what}命令")
        return command

    def _temp_path(self, name: str) -> str:
        self._files += 1
        return os.path.join(self._temp.name, f"{self._files}-{name}").replace("\\", "/")

    @staticmethod
    def _numbers(text: str, count: int) -> list[int]:
        try:
            values = [int(item, 0) for item in tcl_split(text)]
        except ValueError as exc:
            raise ToolError(f"无法解析 OpenOCD 返回的数据：{text[:80]}") from exc
        if len(values) != count:
            raise ToolError(f"OpenOCD 返回了 {len(values)} 个值，应为 {count} 个")
        return values

    def read(self, address: int, length: int) -> bytes:
        command = self._command("read")
        if length >= IMAGE_THRESHOLD and self._images[0]:
            return self._dump(address, length)
        out = bytearray()
        for offset in range(0, length, CHUNK):
            out += self._read_block(command, address + offset, min(CHUNK, length - offset))
        return bytes(out)

    def _read_block(self, command: str, address: int, length: int) -> bytes:
        words = address % 4 == 0 and length % 4 == 0
        if command == "read_memory":
            if words:
                text = self._call(f"read_memory 0x{address:x} 32 {length // 4}")
                values = self._numbers(text, length // 4)
                return struct.pack(f"<{len(values)}I", *(value & 0xFFFFFFFF for value in values))
            return bytes(
                value & 0xFF
                for value in self._numbers(self._call(f"read_memory 0x{address:x} 8 {length}"), length)
            )
        if words:
            values = md_values(self._call(f"mdw 0x{address:x} {length // 4}"), 4)
            if len(values) != length // 4:
                raise ToolError(f"OpenOCD 的 mdw 返回了 {len(values)} 个字，应为 {length // 4} 个")
            return struct.pack(f"<{len(values)}I", *values)
        values = md_values(self._call(f"mdb 0x{address:x} {length}"), 1)
        if len(values) != length:
            raise ToolError(f"OpenOCD 的 mdb 返回了 {len(values)} 个字节，应为 {length} 个")
        return bytes(values)

    def _dump(self, address: int, length: int) -> bytes:
        path = self._temp_path("dump.bin")
        self._call(f"dump_image {tcl_word(path)} 0x{address:x} {length}", COMMAND_TIMEOUT + length / 65536)
        try:
            with open(path, "rb") as file:
                data = file.read()
        finally:
            try:
                os.remove(path)
            except OSError:
                pass
        if len(data) != length:
            raise ToolError(f"OpenOCD 导出了 {len(data)} 字节，应为 {length} 字节")
        return data

    def write_ram(self, address: int, data: bytes) -> None:
        command = self._command("write")
        data = bytes(data)
        if len(data) >= IMAGE_THRESHOLD and self._images[1]:
            path = self._temp_path("load.bin")
            with open(path, "wb") as file:
                file.write(data)
            try:
                self._call(
                    f"load_image {tcl_word(path)} 0x{address:x} bin", COMMAND_TIMEOUT + len(data) / 65536
                )
            finally:
                try:
                    os.remove(path)
                except OSError:
                    pass
            return
        for offset in range(0, len(data), CHUNK):
            self._write_block(command, address + offset, data[offset : offset + CHUNK])

    def _write_block(self, command: str, address: int, data: bytes) -> None:
        words = address % 4 == 0 and len(data) % 4 == 0
        if words:
            values = struct.unpack(f"<{len(data) // 4}I", data)
        else:
            values = tuple(data)
        if command == "write_memory":
            listing = " ".join(f"0x{value:x}" for value in values)
            self._call(f"write_memory 0x{address:x} {32 if words else 8} {{{listing}}}")
            return
        name, size = ("mww", 4) if words else ("mwb", 1)
        for start in range(0, len(values), 256):  # Several writes per request
            batch = values[start : start + 256]
            script = "; ".join(
                f"{name} 0x{address + (start + index) * size:x} 0x{value:x}"
                for index, value in enumerate(batch)
            )
            self._call(script)

    def sample(self, reads: list[tuple[int, int]]) -> tuple[str, list[bytes]]:
        state = self._target_state()
        data = []
        for index, (address, length) in enumerate(reads):
            try:
                data.append(self.read(address, length))
            except Exception as exc:
                exc.read_index = index
                raise
        return state, data

    # --- control and registers -----------------------------------------------------------------------

    def halt(self) -> None:
        self._call("halt")

    def control(self, action: str, reset_type: str) -> dict:
        commands = {"halt": "halt", "resume": "resume", "reset": "reset run", "reset_halt": "reset halt"}
        if action not in commands:
            raise ToolError("未知的目标控制操作")
        # OpenOCD refuses to resume a running core; pyOCD and the window treat that as done.
        if action != "resume" or self._target_state() != "RUNNING":
            self._call(commands[action], 15.0)
            time.sleep(0.05)
        return {"action": action, "state": self._target_state()}

    def read_core_registers(self, names: list[str]) -> list[int]:
        command = self._command("registers")
        mapped = [REGISTER_NAMES.get(name, name) for name in names]
        bad = next((name for name in mapped if not REGISTER_NAME.match(name)), None)
        if bad is not None:
            raise ToolError(f"寄存器名称无效：{bad}")
        if command == "get_reg":
            items = tcl_split(self._call(f"get_reg {{{' '.join(mapped)}}}"))
            values = dict(zip(items[0::2], items[1::2]))
        else:
            values = {}
            for name in mapped:
                match = re.search(r"0x([0-9a-fA-F]+)\s*$", self._call(f"reg {name}").strip())
                if match:
                    values[name] = match.group(1)
        result = []
        for name, original in zip(mapped, names):
            try:
                result.append(int(values[name], 16) & 0xFFFFFFFF)
            except (KeyError, ValueError):
                raise ToolError(f"OpenOCD 没有给出寄存器 {original} 的值") from None
        return result

    def read_mmio(self, address: int, width: int) -> int:
        if width not in (8, 16, 32):
            raise ToolError("访问宽度须为 8、16 或 32 位")
        command = self._command("read")
        try:
            if command == "read_memory":
                return self._numbers(self._call(f"read_memory 0x{address:x} {width} 1"), 1)[0]
            name = {8: "mdb", 16: self._commands.get("mdh"), 32: "mdw"}[width]
            if name is None:  # No mdh: one aligned word, then the half-word in it
                word = md_values(self._call(f"mdw 0x{address & ~3:x}"), 4)[0]
                return (word >> ((address & 3) * 8)) & 0xFFFF
            return md_values(self._call(f"{name} 0x{address:x}"), width // 8)[0]
        except ToolError as exc:
            if exc.code == COMMAND_FAILED:
                raise MmioFault() from exc
            raise
        except IndexError:
            raise MmioFault() from None

    def core_info(self) -> dict:
        """Name and architecture from CPUID; Security Extension from ID_PFR1; FPU from MVFR0 (FPCCR when
        MVFR0 cannot be read)."""
        if self._core is not None:
            return dict(self._core)

        def register(address: int) -> int | None:
            try:
                return self.read_mmio(address, 32)
            except MmioFault:
                return None

        cpuid = register(CPUID)
        name, architecture = "Cortex-M", ""
        if cpuid is not None and cpuid >> 24 == 0x41:
            name, architecture = CORES.get((cpuid >> 4) & 0xFFF, (name, architecture))
        security = False
        if architecture.startswith(("ARMv8-M", "ARMv8.1-M")):
            pfr1 = register(ID_PFR1)
            security = pfr1 is not None and (pfr1 >> 4) & 0xF != 0
        mvfr0 = register(MVFR0)
        fpu = bool(mvfr0 & 0xFF0) if mvfr0 is not None else bool(register(FPCCR))
        self._core = {"name": name, "architecture": architecture, "security_extension": security, "fpu": fpu}
        return dict(self._core)

    def security_state(self) -> str | None:
        if not self.core_info()["security_extension"]:
            return None
        try:
            dscsr = self.read_mmio(DSCSR, 32)
        except MmioFault:
            return None
        return "secure" if dscsr & (1 << 16) else "nonsecure"

    # --- flash ---------------------------------------------------------------------------------------

    @staticmethod
    def _flash_timeout(size: int) -> float:
        return 30.0 + size / 1024 * 0.5

    def _writable(self, address: int, length: int) -> bool:
        return any(
            region.kind == "flash"
            and region.erasable
            and region.start <= address
            and address + length <= region.end
            for region in self._regions
        )

    def program(self, segments: tuple[Segment, ...], preserve: bool, ctx: OperationContext) -> None:
        self._require()
        # Each write_image erase erases whole sectors. Group segments that share a sector
        # before the first write, including chains of segments spanning several sectors.
        groups: list[tuple[int, int, list[Segment]]] = []
        for segment in sorted(segments, key=lambda item: item.address):
            ctx.check_cancel()
            if not self._writable(segment.address, len(segment.data)):
                raise ToolError(
                    f"0x{segment.address:08X} 起的数据不在 OpenOCD flash bank 覆盖的 Flash 区域内，无法烧录；"
                    "请改用 pyOCD 后端，或在目标配置中定义 flash bank"
                )
            units = self.erase_units(segment.address, len(segment.data))
            start, end = units[0].address, units[-1].address + units[-1].size
            if groups and start < groups[-1][1]:
                first, last, parts = groups[-1]
                parts.append(segment)
                groups[-1] = first, max(last, end), parts
            else:
                groups.append((start, end, [segment]))
        self.halt()
        total = sum(len(segment.data) for segment in segments) or 1
        done = 0
        for start, end, parts in groups:
            ctx.check_cancel()
            if preserve:
                data = bytearray(self.read(start, end - start))
            else:
                # Leave leading and trailing bytes to the erase, fill internal gaps explicitly.
                start = parts[0].address
                data = bytearray(b"\xff") * (max(part.end for part in parts) - start)
            for part in parts:
                data[part.address - start : part.end - start] = part.data
            path = self._temp_path("image.bin")
            try:
                with open(path, "wb") as file:
                    file.write(data)
                ctx.check_cancel()
                self._call(
                    f"flash write_image erase {tcl_word(path)} 0x{start:x} bin",
                    self._flash_timeout(len(data)),
                )
            finally:
                try:
                    os.remove(path)
                except OSError:
                    pass
            done += sum(len(part.data) for part in parts)
            ctx.progress("擦写", done / total)

    def erase(self, units: list[EraseUnit], ctx: OperationContext) -> None:
        self.halt()
        for index, unit in enumerate(units):
            ctx.check_cancel()
            self._call(
                f"flash erase_address 0x{unit.address:x} 0x{unit.size:x}", self._flash_timeout(unit.size)
            )
            ctx.progress("擦除", (index + 1) / len(units))

    def erase_chip(self, ctx: OperationContext) -> None:
        regions = [region for region in self._regions if region.kind == "flash" and region.erasable]
        if not regions:
            raise ToolError("当前 OpenOCD 配置没有覆盖 Flash 的 flash bank，无法擦除")
        self.halt()
        for index, region in enumerate(regions):
            ctx.check_cancel()
            self._call(
                f"flash erase_address 0x{region.start:x} 0x{region.length:x}",
                self._flash_timeout(region.length),
            )
            ctx.progress("全片擦除", (index + 1) / len(regions))

    # --- GDB -----------------------------------------------------------------------------------------

    def gdb_start(self, port: int, local_only: bool) -> OpenOcdGdbHandle:
        """Restart OpenOCD (attach, no reset) with a GDB port: ``gdb port`` works only before init."""
        if not local_only:
            raise ToolError(
                "OpenOCD 后端只能监听本机",
                code=GDB_UNSUPPORTED,
                details={"backend": BACKEND, "reason": "local_only"},
            )
        self._require()
        if self._gdb_port is not None:
            raise ToolError(
                f"GDB 服务已在端口 {self._gdb_port} 运行",
                code=GDB_ALREADY_RUNNING,
                details={"port": self._gdb_port},
            )
        port = port or free_port()
        if not port_available(port):
            raise ToolError(f"端口 {port} 已被占用", code=GDB_PORT_IN_USE, details={"port": port})
        self._restart(port, "gdb_start")
        return OpenOcdGdbHandle(self, port)

    def gdb_server(
        self, port: int, local_only: bool, ctx: OperationContext | None = None
    ) -> OpenOcdGdbHandle:
        """The GDB service's way in (debug/gdb.py), the same for every backend."""
        return self.gdb_start(port, local_only)

    def gdb_stop(self) -> None:
        """Restart OpenOCD (attach, no reset) without the GDB port."""
        if self._gdb_port is None:
            return
        if self._exited or self._process is None or not self._process.alive:
            self._gdb_port = None
            return
        self._restart(None, "gdb_stop")

    def _restart(self, gdb_port: int | None, reason: str) -> None:
        """Stop and start OpenOCD again. Starting never halts or resets (only connect() halts), so the
        target keeps running as it was; openocd_state goes stopping → starting → running."""
        process = self._process
        self._state("stopping", reason)
        process.stop()
        self._process = None
        generation = self._generation
        try:
            try:
                self._launch(gdb_port, reason)
            except ToolError as exc:
                if gdb_port is None or exc.code == AMBIGUOUS:
                    raise
                # Keep the connection: bring OpenOCD back without the GDB port, then report the failure.
                self._launch(None, reason)
                raise
        except BaseException:
            if self._process is None:
                if self._generation == generation:
                    # Preflight failed before a replacement process could publish its own state.
                    self._state("stopped", "start_failed", pid=process.pid, exit_code=process.returncode)
                self._shutdown(reason)
            raise

    def _gdb_clients(self, port: int) -> list[dict]:
        with self._guard:
            return [dict(client) for client in self._clients] if self._gdb_port == port else []

    def _gdb_sessions(self, port: int) -> int:
        with self._guard:
            return self._sessions if self._gdb_port == port else 0
