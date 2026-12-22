"""What the worker reads for fault analysis and the register viewer (docs/fault-api.md).

``core_snapshot`` reads the raw core state: core registers, the system control block, the stacks, the
code around the PC and the vector table. ``read_mmio`` reads peripheral registers one bus access each.
Nothing is interpreted here; core/fault.py analyses a snapshot in the window process, also offline later.
"""

from __future__ import annotations

import base64
from datetime import datetime

from .models import ToolError, number

RUNNING_STATES = {"RUNNING", "SLEEPING"}  # Resumed after a snapshot that paused them.
SCB = {
    "cpuid": 0xE000ED00,
    "icsr": 0xE000ED04,
    "vtor": 0xE000ED08,
    "aircr": 0xE000ED0C,
    "ccr": 0xE000ED14,
    "shcsr": 0xE000ED24,
    "cfsr": 0xE000ED28,
    "hfsr": 0xE000ED2C,
    "dfsr": 0xE000ED30,
    "mmfar": 0xE000ED34,
    "bfar": 0xE000ED38,
    "afsr": 0xE000ED3C,
    "sfsr": 0xE000EDE4,
    "sfar": 0xE000EDE8,
    "dhcsr": 0xE000EDF0,
    "demcr": 0xE000EDFC,
    "fpccr": 0xE000EF34,
}
NS_ALIAS = 0x20000  # 0xE002EDxx: the Non-secure view of the SCB, for a debugger with Secure access.
SYSTEM_NS = ("vtor", "ccr", "shcsr", "cfsr", "mmfar")
MAINLINE_ONLY = {"cfsr", "hfsr", "mmfar", "bfar", "afsr"}
SECURITY_ONLY = {"sfsr", "sfar"}
DHCSR_S_SDE = 1 << 20  # Secure debug allowed
BASELINE = {"ARMv6-M", "ARMv8-M Baseline"}
COMMON_REGISTERS = (
    *(f"r{n}" for n in range(13)),
    "sp",
    "lr",
    "pc",
    "xpsr",
    "msp",
    "psp",
    "control",
    "primask",
)
MAINLINE_REGISTERS = ("basepri", "faultmask")
SECURITY_REGISTERS = ("msp_s", "psp_s", "msp_ns", "psp_ns", "msplim_s", "psplim_s")
SECURE_ONLY_REGISTERS = {"msp_s", "psp_s", "msplim_s", "psplim_s"}
STACK_POINTERS = ("msp", "psp", "msp_s", "psp_s", "msp_ns", "psp_ns")
VECTOR_BYTES = 64
MAX_STACK_BYTES, MAX_CODE_BYTES = 16384, 256
MAX_MMIO = 1024
BUS_FAULT_TEXT = "读取失败：总线错误（地址没有映射，或外设未上电、没有时钟）"


class MmioFault(ToolError):
    """A register read the bus refused; ``kind`` is ``bus_fault`` or ``secure``. Not a lost connection."""

    def __init__(self, message: str = BUS_FAULT_TEXT, kind: str = "bus_fault"):
        super().__init__(message)
        self.kind = kind


def register_names(core: dict) -> list[str]:
    """The core registers a snapshot reads, by pyOCD name, for this kind of core."""
    names = list(COMMON_REGISTERS)
    if core.get("architecture") not in BASELINE:
        names += MAINLINE_REGISTERS
    if core.get("security_extension"):
        names += SECURITY_REGISTERS
    return names


def system_names(core: dict) -> list[str]:
    names = []
    for name in SCB:
        if name in MAINLINE_ONLY and core.get("architecture") in BASELINE:
            continue
        if name in SECURITY_ONLY and not core.get("security_extension"):
            continue
        if name == "fpccr" and not core.get("fpu"):
            continue
        names.append(name)
    return names


def snapshot_request(params: dict) -> dict:
    """The ``core_snapshot`` request with its defaults (docs/fault-api.md#快照-core_snapshot)."""

    def flag(key: str, default: bool) -> bool:
        value = params.get(key, default)
        if not isinstance(value, bool):
            raise ToolError(f"{key} 须为 true 或 false")
        return value

    def bounded(key: str, default: int, limit: int, label: str) -> int:
        value = number(params.get(key, default), label)
        if not 0 <= value <= limit:
            raise ToolError(f"{label}须在 0–{limit} 字节之间")
        return value

    return {
        "halt": flag("halt", True),
        "keep_halted": flag("keep_halted", False),
        "stack_bytes": bounded("stack_bytes", 1024, MAX_STACK_BYTES, "栈读取长度"),
        "code_bytes": bounded("code_bytes", 32, MAX_CODE_BYTES, "代码读取长度"),
    }


def _state(backend) -> str:
    return str(backend.info().get("state", "")).upper()


def _region(regions, address: int, length: int, kinds: set[str]):
    for region in regions:
        if (
            region.kind in kinds
            and region.readable
            and region.start <= address
            and address + length <= region.end
        ):
            return region
    return None


def take_snapshot(backend, params: dict, ctx) -> dict:
    """Read a core snapshot v1. Pauses the CPU when asked and needed, and resumes only what it paused."""
    request = snapshot_request(params)
    info = backend.info()
    core = backend.core_info()
    state_before = str(info.get("state", "")).upper()
    pause = request["halt"] and state_before != "HALTED"
    halted = False
    snapshot: dict = {
        "format": "daplink-tools/core-snapshot",
        "version": 1,
        "time": datetime.now().astimezone().isoformat(timespec="milliseconds"),
        "target": getattr(backend.config, "target", "") or "",
        "probe": {
            key: info.get(source)
            for key, source in (
                ("backend", "backend_id"),
                ("probe_type", "probe_type"),
                ("probe_id", "probe_id"),
            )
        },
        "request": request,
        "core": {key: core.get(key) for key in ("name", "architecture", "security_extension", "fpu")},
        "state_before": state_before,
    }
    try:
        if pause:
            backend.halt()
            halted = True
        ctx.check_cancel()
        cpu_halted = (_state(backend) if halted else state_before) == "HALTED"
        body = _read(backend, core, request, cpu_halted)
    except BaseException:
        if halted and state_before in RUNNING_STATES:
            try:
                backend.control("resume", backend.config.reset_type)
            except Exception:
                pass  # The read failure is the error to report.
        raise
    if halted and state_before in RUNNING_STATES and not request["keep_halted"]:
        try:
            backend.control("resume", backend.config.reset_type)
        except Exception as exc:
            snapshot["warning"] = f"读取完成，但恢复运行失败：{exc}"
    snapshot["halted"] = halted
    try:
        snapshot["state_after"] = _state(backend)
    except Exception:
        snapshot["state_after"] = ""
    snapshot.update(body)
    return snapshot


def _read(backend, core: dict, request: dict, cpu_halted: bool) -> dict:
    secure_extension = bool(core.get("security_extension"))
    errors: dict[str, str] = {}

    def failed(name: str, exc: Exception, unreadable: dict) -> None:
        if backend.is_transport_error(exc):
            raise exc
        if isinstance(exc, MmioFault) and exc.kind == "secure":
            unreadable[name] = "secure"
        else:
            unreadable[name], errors[name] = "error", str(exc) or type(exc).__name__

    # DHCSR first: S_SDE tells whether this debug connection may see the Secure state.
    system_unreadable: dict[str, str] = {}
    values: dict[str, int] = {}
    try:
        values["dhcsr"] = backend.read_mmio(SCB["dhcsr"], 32)
    except Exception as exc:
        failed("dhcsr", exc, system_unreadable)
    secure_debug = secure_extension and bool(values.get("dhcsr", 0) & DHCSR_S_SDE)
    system: dict[str, int] = {}
    for name in system_names(core):
        if name in values:
            system[name] = values[name]
        elif name in system_unreadable:
            continue
        elif name in SECURITY_ONLY and not secure_debug:
            system_unreadable[name] = "secure"
        else:
            try:
                system[name] = backend.read_mmio(SCB[name], 32)
            except Exception as exc:
                failed(name, exc, system_unreadable)
    system_ns = None
    if secure_debug:
        system_ns = {}
        for name in SYSTEM_NS:
            if name in system_names(core):
                try:
                    system_ns[name] = backend.read_mmio(SCB[name] + NS_ALIAS, 32)
                except Exception as exc:
                    failed(f"{name}_ns", exc, system_unreadable)

    registers: dict[str, int] = {}
    core_unreadable: dict[str, str] = {}
    names = register_names(core)
    if not cpu_halted:
        core_unreadable = dict.fromkeys(names, "running")
    else:
        wanted = []
        for name in names:
            if secure_extension and not secure_debug and name in SECURE_ONLY_REGISTERS:
                core_unreadable[name] = "secure"
            else:
                wanted.append(name)
        try:
            registers.update(zip(wanted, backend.read_core_registers(wanted)))
        except Exception as exc:
            if backend.is_transport_error(exc):
                raise
            for name in wanted:  # Find which ones fail.
                try:
                    registers[name] = backend.read_core_registers([name])[0]
                except Exception as one:
                    failed(name, one, core_unreadable)
        registers = {name: registers[name] & 0xFFFFFFFF for name in names if name in registers}

    security_state = None
    if secure_extension:
        try:
            security_state = backend.security_state()
        except Exception as exc:
            if backend.is_transport_error(exc):
                raise
    memory, skipped = _memory(backend, request, registers, system, cpu_halted)
    out = {
        "security_state": security_state,
        "registers": registers,
        "unreadable": {**core_unreadable, **system_unreadable},
    }
    if errors:
        out["errors"] = errors
    out["system"] = system
    if system_ns is not None:
        out["system_ns"] = system_ns
    out["memory"], out["skipped"] = memory, skipped
    return out


def _memory(backend, request: dict, registers: dict, system: dict, cpu_halted: bool) -> tuple[list, list]:
    regions = backend.regions()
    memory, skipped = [], []

    def read(entry: dict, address: int, length: int) -> None:
        try:
            data = backend.read(address, length)
        except Exception as exc:
            if backend.is_transport_error(exc):
                raise
            skipped.append({**entry, "address": address, "reason": "error"})
            return
        memory.append(
            {**entry, "address": address, "length": len(data), "data": base64.b64encode(data).decode("ascii")}
        )

    if cpu_halted and registers:
        seen = set()
        for name in STACK_POINTERS:
            value = registers.get(name)
            if value is None or value in seen:
                continue
            seen.add(value)
            region = _region(regions, value, 1, {"ram"})
            if region is None:
                skipped.append({"role": "stack", "register": name, "address": value, "reason": "not_in_ram"})
                continue
            length = min(request["stack_bytes"], region.end - value)
            if length > 0:
                read({"role": "stack", "register": name}, value, length)
        pc = registers.get("pc")
        if pc is not None and request["code_bytes"]:
            region = _region(regions, pc, 1, {"flash", "ram"})
            if region is None:
                skipped.append({"role": "code", "address": pc, "reason": "not_readable"})
            else:
                start = (pc & ~3) - request["code_bytes"] // 2
                end = min(start + request["code_bytes"], region.end)
                start = max(start, region.start)
                if end > start:
                    read({"role": "code"}, start, end - start)
    elif not cpu_halted:
        skipped += [{"role": "stack", "reason": "running"}, {"role": "code", "reason": "running"}]
    vtor = system.get("vtor")
    if vtor is not None:
        if _region(regions, vtor, VECTOR_BYTES, {"flash", "ram"}) is None:
            skipped.append({"role": "vectors", "address": vtor, "reason": "not_readable"})
        else:
            read({"role": "vectors"}, vtor, VECTOR_BYTES)
    return memory, skipped


def mmio_request(params: dict) -> list[tuple[int, int]]:
    items = params.get("registers")
    if not isinstance(items, list) or not 1 <= len(items) <= MAX_MMIO:
        raise ToolError(f"寄存器须为 1 到 {MAX_MMIO} 个")
    reads = []
    for item in items:
        if not isinstance(item, dict):
            raise ToolError("每个寄存器须包含 address 和 width")
        address = number(item.get("address", ""), "地址")
        width = item.get("width", 32)
        if width not in (8, 16, 32) or isinstance(width, bool):
            raise ToolError("寄存器宽度须为 8、16 或 32")
        if not 0 <= address <= 0xFFFFFFFF or address % (width // 8):
            raise ToolError(f"地址 0x{address:08X} 没有按 {width} 位对齐")
        reads.append((address, width))
    return reads


def read_mmio(backend, params: dict, ctx) -> dict:
    """Each register with one bus access of its width; one failing does not stop the others."""
    values = []
    for address, width in mmio_request(params):
        ctx.check_cancel()
        try:
            values.append({"address": address, "width": width, "value": backend.read_mmio(address, width)})
        except Exception as exc:
            if backend.is_transport_error(exc):
                raise
            kind = exc.kind if isinstance(exc, MmioFault) else "error"
            message = str(exc) if isinstance(exc, MmioFault) else f"读取失败：{exc}"
            values.append({"address": address, "width": width, "error": kind, "message": message})
    return {"values": values, "state": _state(backend)}
