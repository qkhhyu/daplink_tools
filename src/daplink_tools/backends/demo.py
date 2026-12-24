from __future__ import annotations

import math
import struct
import time

from daplink_tools.backends import demo_fault
from daplink_tools.backends.demo_uart import DemoUart
from daplink_tools.core.diagnostics import SCB, MmioFault
from daplink_tools.core.models import (
    STORAGE_CAPABILITIES,
    ConnectionConfig,
    EraseUnit,
    OperationContext,
    Region,
    Segment,
    ToolError,
)
from daplink_tools.core.probes import (
    BUSY,
    descriptors,
    details,
    driver_error,
    driver_status,
    pick,
    probe_key,
    require_backend,
    type_name,
)
from daplink_tools.core.recovery import recovery_capabilities, recovery_target

# (serial number, description, vendor) of the simulated probes; all of them reach the same target.
DEMO_PROBES = {
    "cmsisdap": ("DEMO-CMSIS-DAP-001", "模拟探针 · 不访问硬件", "模拟设备"),
    "jlink": ("801000001", "模拟 J-Link · 不访问硬件", "SEGGER（模拟）"),
}
# A settings record on the last RRAM page, so backups and comparisons have something to show.
DEMO_SETTINGS_ADDRESS = 0x0017C000
DEMO_SETTINGS = b"SETTINGS\x01\x00\x34\x00" + b"node=demo-01;channel=17;interval=1000;".ljust(52, b"\x00")
# The variables of examples/sample-firmware/sample.elf (docs/watch-api.md): its .data section as the startup
# code leaves it in RAM; .bss (0x20000070–0x2000009F) stays zero. g_tick, g_temperature and g_samples then
# change while the simulated CPU runs.
SAMPLE_DATA_ADDRESS = 0x20000000
SAMPLE_DATA = bytes.fromhex(
    "0000000001000000580100000000ac41390054015601570158010000b0ff0000"
    "0000a0c012000000000000000000000008000020000000000000000000403540"
    "01000000010100000000000000000000000000000000e03fd6ffffffffffffff"
    "0102030405060708090a0b0c0000ac41"
)
SAMPLE_TICK, SAMPLE_TEMPERATURE, SAMPLE_SAMPLES = 0x20000078, 0x2000006C, 0x2000007C
SCENARIOS = {
    "mixed": "CMSIS-DAP 与 J-Link 各一台",
    "missing_sdk": "J-Link 软件库缺失，CMSIS-DAP 照常可用",
    "jlink_busy": "J-Link 可以发现，连接时报告被其它程序占用",
    "duplicate_serial": "两台 CMSIS-DAP 的完整序列号相同",
    "no_probes": "驱动正常，没有探针",
    "fault": "CMSIS-DAP 与 J-Link 各一台；目标停在 UsageFault，Flash 中是示例固件",
}
DHCSR_HALTED = (1 << 17) | (1 << 1)  # S_HALT, C_HALT


class DemoBackend:
    """Explicit, deterministic in-memory adapter. Never imports USB or pyOCD.

    The scenario only changes which simulated probes exist and how connecting to them fails. It is chosen
    explicitly with demo mode and never replaces a real driver that failed.
    """

    def __init__(self, scenario: str = "mixed"):
        if scenario not in SCENARIOS:
            raise ValueError(f"unknown demo scenario: {scenario}")
        self.scenario = scenario
        self.connected = False
        self.config = None
        self._probe: tuple[str, str, str] | None = None  # (probe type, serial number, description)
        self.state = "RUNNING"
        self._regions = [
            Region("RRAM", 0, 0x17D000, "flash", erasable=True, blocksize=4096),
            Region("UICR", 0x00FFD000, 0x1000, "flash", writable=False, blocksize=4),
            Region("RAM", 0x20000000, 0x40000, "ram"),
        ]
        self._memory = {
            0: bytearray(b"\xff" * 0x17D000),
            0x00FFD000: bytearray(b"\xff" * 0x1000),
            0x20000000: bytearray(0x40000),
        }
        self._memory[0][DEMO_SETTINGS_ADDRESS : DEMO_SETTINGS_ADDRESS + len(DEMO_SETTINGS)] = DEMO_SETTINGS
        ram = self._memory[0x20000000]
        ram[SAMPLE_DATA_ADDRESS - 0x20000000 : SAMPLE_DATA_ADDRESS - 0x20000000 + len(SAMPLE_DATA)] = (
            SAMPLE_DATA
        )
        self._core = demo_fault.RUNNING
        # DFSR.HALTED: set once a debugger halts the CPU, until software clears it.
        self._debug_halted = False
        if scenario == "fault":
            self._memory[0][: len(demo_fault.SAMPLE_IMAGE)] = demo_fault.SAMPLE_IMAGE
            self._set_core(demo_fault.FAULT)
        self._run_seconds = 0.0  # Time the simulated CPU has run since the last reset.
        self._run_since = time.monotonic()
        self._run_shown = -1
        self._rtt_boot = 0
        self._rtt_heartbeat = 0.0
        # SIM-UART0 (docs/serial-api.md): prints the boot line of each reset and answers lines.
        self.uart = DemoUart(DEMO_PROBES["cmsisdap"][0])
        self._init_rtt()

    def _drivers(self) -> list[dict]:
        if self.scenario == "missing_sdk":
            jlink = driver_status("jlink", "missing_dependency", "未找到 J-Link 软件库（模拟）")
        else:
            jlink = driver_status("jlink")
        return [driver_status("cmsisdap"), jlink]

    def _found(self, probe_type: str) -> list[tuple[str, str, str]]:
        if self.scenario == "no_probes" or (probe_type == "jlink" and self.scenario == "missing_sdk"):
            return []
        return [DEMO_PROBES[probe_type]] * (
            2 if (self.scenario, probe_type) == ("duplicate_serial", "cmsisdap") else 1
        )

    def discover(self) -> dict:
        probes = []
        for probe_type in DEMO_PROBES:
            probes += descriptors(probe_type, self._found(probe_type), transport=["swd"], simulated=True)
        return {"probes": probes, "drivers": self._drivers()}

    def targets(self) -> list[str]:
        return ["nrf54l", "cortex_m"]

    def connect(self, config: ConnectionConfig) -> dict:
        require_backend(config)  # OpenOCD connections go to the OpenOCD backend (backends/router.py).
        status = next(item for item in self._drivers() if item["probe_type"] == config.probe_type)
        if status["state"] != "available":
            raise driver_error(status, config.probe_id)
        found = [probe for probe in self._found(config.probe_type) if probe[0] == config.probe_id]
        serial, description, _ = pick(found, config.probe_type, config.probe_id)
        if self.scenario == "jlink_busy" and config.probe_type == "jlink":
            raise ToolError(
                f"{type_name('jlink')} 探针 {serial} 正被其它程序占用（模拟）",
                code=BUSY,
                details=details("jlink", serial),
            )
        self.config, self.connected = config, True
        self._probe = config.probe_type, serial, description
        if config.connect_mode != "attach":
            self.halt()
        return self.info()

    def disconnect(self) -> None:
        self.connected, self.config = False, None

    @staticmethod
    def is_transport_error(error: Exception) -> bool:
        return isinstance(error, OSError)  # Simulated transfer failures; no pyOCD import.

    def info(self) -> dict:
        probe_type, serial, description = self._probe or ("cmsisdap", *DEMO_PROBES["cmsisdap"][:2])
        return {
            "backend": "DEMO · 不访问硬件",
            "backend_id": "pyocd",  # Demo mode simulates the pyOCD backend; it is not a backend type.
            "target": "nRF54L15 (模拟)",
            "probe_type": probe_type,
            "probe_id": serial,
            "probe_key": probe_key(probe_type, serial),
            "probe": description,
            "actual_frequency": None,
            "transport_capabilities": ["swd"],
            "frequency": self.config.frequency if self.config else 0,
            "connect_mode": self.config.connect_mode if self.config else "",
            "reset_type": self.config.reset_type if self.config else "",
            "state": self.state,
            "regions": [region.to_dict() for region in self._regions],
            "capabilities": [
                "program",
                "verify",
                "read",
                "write",
                "erase_range",
                "erase_all",
                *recovery_capabilities(self.config),
                "control",
                "rtt",
                "watch",
                "core_snapshot",
                "read_mmio",
                "gdb",
                *STORAGE_CAPABILITIES,
            ],
            "svd": None,  # The window opens a file; pyOCD's own SVDs are tested without a target.
        }

    def regions(self) -> list[Region]:
        return self._regions

    def gdb_server(self, port: int, local_only: bool, ctx: OperationContext):
        """The simulated GDB server over this target (docs/debug-api.md#模拟)."""
        from daplink_tools.debug.gdb import GDB_PORT_IN_USE

        from .demo_gdb import DemoGdbTarget, MiniGdbServer, port_in_use

        try:
            server = MiniGdbServer(DemoGdbTarget(self), port, local_only)
        except OSError as exc:
            message = (
                f"端口 {port} 已被其它程序占用，请换一个端口或选“自动”" if port_in_use(exc) else str(exc)
            )
            raise ToolError(message, code=GDB_PORT_IN_USE, details={"port": port}) from exc
        server.start()
        return server

    def _locate(self, address: int, length: int):
        for region in self._regions:
            if region.start <= address and address + length <= region.end:
                return self._memory[region.start], address - region.start
        raise ToolError("地址超出模拟内存")

    def erase_units(self, address: int, length: int) -> list[EraseUnit]:
        if address < 0 or address + length > self._regions[0].end:
            raise ToolError("擦除范围不在模拟 Flash 内")
        first = address // 4096 * 4096
        return [EraseUnit(addr, 4096, self._regions[0].name) for addr in range(first, address + length, 4096)]

    def read(self, address: int, length: int) -> bytes:
        self._run()
        memory, offset = self._locate(address, length)
        return bytes(memory[offset : offset + length])

    def sample(self, reads: list[tuple[int, int]]) -> tuple[str, list[bytes]]:
        state, data = self.state, []
        for index, (address, length) in enumerate(reads):
            try:
                data.append(self.read(address, length))
            except Exception as exc:
                exc.read_index = index
                raise
        return state, data

    def _run(self) -> None:
        """Advance the sample firmware's variables by the time the CPU has been running."""
        now = time.monotonic()
        if self.state == "RUNNING":
            self._run_seconds += now - self._run_since
        self._run_since = now
        ms = int(self._run_seconds * 1000)
        if ms == self._run_shown:
            return
        self._run_shown = ms
        seconds = ms / 1000
        step = ms // 100  # g_samples moves along by one every 100 ms.
        wave = [round(1000 * math.sin(2 * math.pi * (step + i) / 16)) for i in range(16)]
        self.write_ram(SAMPLE_TICK, struct.pack("<I", ms & 0xFFFFFFFF))
        self.write_ram(
            SAMPLE_TEMPERATURE, struct.pack("<f", 21.5 + 1.5 * math.sin(2 * math.pi * seconds / 30))
        )
        self.write_ram(SAMPLE_SAMPLES, struct.pack("<16h", *wave))

    def halt(self) -> None:
        self._run()
        self.state = "HALTED"
        self._debug_halted = True
        self.uart.run(False)

    # --- fault analysis and registers (backends/demo_fault.py) ------------------------------------

    def _set_core(self, core: dict) -> None:
        """Switch the simulated core state; its stack bytes go into RAM where its SP points."""
        self._core = core
        address, data = core["stack"]
        self.write_ram(address, data)

    def core_info(self) -> dict:
        return dict(demo_fault.CORE)

    def read_core_registers(self, names: list[str]) -> list[int]:
        if self.state != "HALTED":
            raise ToolError("CPU 未暂停，内核寄存器读不到（模拟）")
        registers = self._core["registers"]
        missing = [name for name in names if name not in registers]
        if missing:
            raise ToolError(f"模拟内核没有寄存器 {missing[0]}")
        return [registers[name] for name in names]

    def read_mmio(self, address: int, width: int) -> int:
        word = address & ~3
        shift = (address - word) * 8
        mask = (1 << width) - 1
        system = {value: name for name, value in SCB.items()}
        if word in system:
            value = self._core["system"].get(system[word], 0)
            if system[word] == "dhcsr":
                value = value & ~DHCSR_HALTED | (DHCSR_HALTED if self.state == "HALTED" else 0)
            elif system[word] == "dfsr":
                value = value & ~1 | int(self._debug_halted)
            return (value >> shift) & mask
        if word - 0x20000 in system:  # The Non-secure alias of the SCB
            return (self._core["system_ns"].get(system[word - 0x20000], 0) >> shift) & mask
        if word in demo_fault.PERIPHERALS:
            return (demo_fault.PERIPHERALS[word] >> shift) & mask
        if any(start <= address < end for start, end in demo_fault.BLOCKS):
            return 0
        try:
            data = self.read(address, width // 8)
        except ToolError:
            raise MmioFault() from None
        return int.from_bytes(data, "little")

    def security_state(self) -> str | None:
        return "secure"

    def program(self, segments: tuple[Segment, ...], preserve: bool, ctx: OperationContext) -> None:
        self.halt()
        if not preserve:
            units = {
                unit.address: unit
                for segment in segments
                for unit in self.erase_units(segment.address, len(segment.data))
            }
            self.erase(list(units.values()), ctx)
        for index, segment in enumerate(segments):
            ctx.check_cancel()
            memory, offset = self._locate(segment.address, len(segment.data))
            memory[offset : offset + len(segment.data)] = segment.data
            ctx.progress("擦写", (index + 1) / len(segments))

    def write_ram(self, address: int, data: bytes) -> None:
        memory, offset = self._locate(address, len(data))
        memory[offset : offset + len(data)] = data

    def erase(self, units: list[EraseUnit], ctx: OperationContext) -> None:
        self.halt()
        for index, unit in enumerate(units):
            ctx.check_cancel()
            memory, offset = self._locate(unit.address, unit.size)
            memory[offset : offset + unit.size] = b"\xff" * unit.size
            ctx.progress("擦除", (index + 1) / len(units))

    def erase_chip(self, ctx: OperationContext) -> None:
        self.erase(self.erase_units(0, self._regions[0].length), ctx)

    def recover(self, config: ConnectionConfig, ctx: OperationContext) -> None:
        recovery_target(config)
        self.connect(config)
        self.halt()
        ctx.check_cancel()
        for region in self._regions:
            if region.kind == "flash":
                self._memory[region.start][:] = b"\xff" * region.length

    def control(self, action: str, reset_type: str) -> dict:
        if action not in {"halt", "resume", "reset", "reset_halt"}:
            raise ToolError("未知目标控制操作")
        self._run()
        self.state = "HALTED" if action in {"halt", "reset_halt"} else "RUNNING"
        self._debug_halted = self._debug_halted or self.state == "HALTED"
        if action in {"reset", "reset_halt"}:
            self._run_seconds, self._run_shown = 0.0, -1
            if self._core is not demo_fault.RUNNING:
                self._set_core(demo_fault.RUNNING)  # A reset clears the fault.
            self._init_rtt()
        else:
            self.uart.run(self.state == "RUNNING")
        return {"action": action, "state": self.state}

    def _init_rtt(self) -> None:
        """32-bit demo firmware, laid out exactly like a target RTT control block."""
        from daplink_tools.rtt.memory import DESCRIPTOR, HEADER, RTT_ID

        self._rtt_boot += 1
        self.uart.reset(self._rtt_boot, self.state == "RUNNING")
        address = 0x20010000
        self.write_ram(address, HEADER.pack(RTT_ID, 2, 1))
        for index, (name, buffer) in enumerate(
            [(b"Terminal\0", 0x20011000), (b"Events\0", 0x20012000), (b"Terminal\0", 0x20013000)]
        ):
            name_address = 0x20010100 + index * 32
            self.write_ram(name_address, name)
            self.write_ram(buffer, bytes(4096))
            self.write_ram(
                address + HEADER.size + index * DESCRIPTOR.size,
                DESCRIPTOR.pack(name_address, buffer, 4096, 0, 0, 0),
            )
        self._rtt_push(0, f"[INF] Demo boot {self._rtt_boot}; RTT ready\n".encode())
        self._rtt_heartbeat = time.monotonic()

    def _rtt_push(self, channel: int, data: bytes) -> int:
        desc = 0x20010000 + 24 + channel * 24
        words = list(struct.unpack("<6I", self.read(desc, 24)))
        _, buffer, size, write, read, _ = words
        count = min(len(data), (read - write - 1) % size)
        first = min(count, size - write)
        self.write_ram(buffer + write, data[:first])
        self.write_ram(buffer, data[first:count])
        self.write_ram(desc + 12, struct.pack("<I", (write + count) % size))
        return count

    def rtt_tick(self) -> None:
        if self.state != "RUNNING":
            return
        desc = 0x20010000 + 24 + 2 * 24
        _, buffer, size, write, read, _ = struct.unpack("<6I", self.read(desc, 24))
        count = (write - read) % size
        if count:
            first = min(count, size - read)
            data = self.read(buffer + read, first)
            if first < count:
                data += self.read(buffer, count - first)
            self.write_ram(desc + 16, struct.pack("<I", write))
            self._rtt_push(0, b"[ECHO] " + data)
        now = time.monotonic()
        if now - self._rtt_heartbeat >= 1:
            self._rtt_push(1, b"[DBG] heartbeat\n")
            self._rtt_heartbeat = now
