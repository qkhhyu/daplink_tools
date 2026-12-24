from __future__ import annotations

import errno
import os
import time
import traceback
from tempfile import TemporaryDirectory

from daplink_tools.core.diagnostics import MmioFault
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
    TARGET_CONNECT_FAILED,
    details,
    probe_key,
    require_backend,
    type_name,
)
from daplink_tools.core.recovery import recovery_capabilities

from .nrf54_recovery import NordicRecovery
from .probe_registry import ProbeRegistry

# nRF54L series: pyOCD names both memories "flash"; show what they are.
NRF54L_REGION_NAMES = {0x00000000: "RRAM", 0x00FFD000: "UICR"}
# Only an explicit report that another program holds the probe counts as busy; libusb says -6.
BUSY_TEXT = ("resource busy", "already in use", "in use by another", "used by another")
LIBUSB_ERROR_BUSY = -6
# Debug Halting Control and Status Register (Armv7-M / Armv8-M) and the state bits pyOCD's get_state reads.
DHCSR = 0xE000EDF0
S_HALT, S_SLEEP, S_LOCKUP, S_RETIRE_ST, S_RESET_ST = 1 << 17, 1 << 18, 1 << 19, 1 << 24, 1 << 25


def _align_up(value: int, alignment: int) -> int:
    return (value + alignment - 1) // alignment * alignment


def _buffers_fit(buffers: list[int], size: int, workspace: tuple[int, int], memory_map) -> bool:
    """Every buffer lies wholly in RAM, outside the algorithm workspace, and apart from the others."""
    spans = sorted((start, start + size) for start in buffers)
    for start, end in spans:
        ram = memory_map.get_region_for_address(start)
        if ram is None or not ram.is_ram or end - 1 > ram.end:
            return False
        if start < workspace[1] and end > workspace[0]:
            return False
    return all(previous[1] <= current[0] for previous, current in zip(spans, spans[1:]))


def _connect_failure(exc: Exception) -> str:
    detail = str(exc) or type(exc).__name__
    return (
        f"无法连接目标：{detail}\n"
        "请依次检查：SWDIO / SWCLK / GND 接线和目标供电；降低 SWD 时钟后重试；"
        "探针是否正被 Keil、IDE 等其他调试软件占用。"
        "芯片若已开启 APPROTECT 调试保护，本工具不会自动整片擦除解锁。"
    )


def _busy(exc: BaseException | None) -> bool:
    """Whether the driver said plainly that another program holds the probe. Unknown failures are not."""
    seen = set()
    while exc is not None and id(exc) not in seen:
        seen.add(id(exc))
        if (
            getattr(exc, "errno", None) == errno.EBUSY
            or getattr(exc, "backend_error_code", None) == LIBUSB_ERROR_BUSY
        ):
            return True
        if any(text in str(exc).lower() for text in BUSY_TEXT):
            return True
        exc = exc.__cause__ or exc.__context__
    return False


def _open_failure(exc: Exception, config: ConnectionConfig) -> ToolError:
    reason = str(exc) or type(exc).__name__
    info = details(config.probe_type, config.probe_id, reason=reason)
    if _busy(exc):
        return ToolError(
            f"{type_name(config.probe_type)} 探针 {config.probe_id} 正被其它程序占用：{reason}\n"
            "请关闭正在使用它的调试软件（IDE、J-Link Commander、其它烧录工具）后重试。",
            code=BUSY,
            details=info,
        )
    return ToolError(_connect_failure(exc), code=TARGET_CONNECT_FAILED, details=info)


def _wire_protocols(probe) -> list[str] | None:
    """SWD / JTAG as the opened probe reports them; None when it cannot say."""
    try:
        protocols = probe.supported_wire_protocols
    except Exception:
        return None
    if protocols is None:
        return None
    names = [getattr(protocol, "name", str(protocol)).lower() for protocol in protocols]
    return [name for name in ("swd", "jtag") if name in names]


class PyOcdBackend:
    """Owns one pyOCD session. Only the worker's operation thread calls this adapter."""

    def __init__(self, registry: ProbeRegistry | None = None):
        self.session = None
        self.config: ConnectionConfig | None = None
        self.registry = registry or ProbeRegistry.default()
        self._project_dir = TemporaryDirectory(prefix="daplink-pyocd-")

    @property
    def connected(self) -> bool:
        return self.session is not None

    def discover(self) -> dict:
        return self.registry.discover()

    @staticmethod
    def targets() -> list[str]:
        from pyocd.target import TARGET

        return sorted(TARGET)

    def connect(self, config: ConnectionConfig) -> dict:
        self._open(config)
        try:
            return self.info()
        except BaseException:
            self.disconnect()
            raise

    def recover(self, config: ConnectionConfig, ctx: OperationContext) -> None:
        recovery = NordicRecovery(config, ctx)
        self._open(config, recovery)

    def _open(self, config: ConnectionConfig, recovery: NordicRecovery | None = None) -> None:
        from pyocd.core.session import Session

        require_backend(config)  # OpenOCD connections go to the OpenOCD backend (backends/router.py).
        self.disconnect()
        probe = self.registry.resolve(config.probe_type, config.probe_id)
        options = {
            "target_override": config.target,
            "frequency": config.frequency,
            "connect_mode": "halt" if recovery else config.connect_mode,
            "dap_protocol": "swd",  # SWD only for now; a probe that also speaks JTAG changes nothing.
            "auto_unlock": False,
            "resume_on_disconnect": False,
            "no_config": True,
            # No project files exist here, so pyocd_user.py cannot be implicitly loaded.
            "project_dir": self._project_dir.name,
            "cache.enable_memory": False,
            "cache.enable_register": False,
            "cache.read_code_from_elf": False,
            "hide_programming_progress": True,
        }
        if config.probe_type == "jlink":
            # pyOCD powers the target from a J-Link by default and the SEGGER library may open dialogs;
            # this tool does neither. The target name stays pyOCD's, not a SEGGER device name.
            options["jlink.power"] = False
            options["jlink.non_interactive"] = True
        if config.pack:
            options["pack"] = [config.pack]
        # pyOCD changes the process cwd while constructing a session. Keep its isolated
        # project for script lookup, but never leave user output in that temporary folder.
        cwd = os.getcwd()
        try:
            session = Session(probe, auto_open=False, options=options)
        finally:
            os.chdir(cwd)
        try:
            if recovery:
                session.delegate = recovery
            session.open()
            if recovery:
                if not recovery.completed:
                    raise ToolError("未执行 CTRL-AP Recover，请检查 pyOCD 目标支持")
                session.target.halt()
                session.target.flush()
                if session.target.get_state().name != "HALTED":
                    raise ToolError("Recover 后未能暂停目标，无法查空")
        except Exception as exc:
            traceback.print_exc()  # stderr reaches the UI log as diagnostics
            self._close_quietly(session)
            if isinstance(exc, ToolError):
                raise
            if recovery and recovery.started:
                raise ToolError(f"Recover 已发出，无法确认擦除结果：{exc}") from exc
            raise _open_failure(exc, config) from exc
        except BaseException:
            self._close_quietly(session)
            raise
        self.session, self.config = session, config

    @staticmethod
    def _close_quietly(session) -> None:
        try:
            session.close()
        except Exception:
            pass

    def disconnect(self) -> None:
        session, self.session = self.session, None
        self.config = None
        if session is not None:
            session.close()

    @staticmethod
    def is_transport_error(error: Exception) -> bool:
        from pyocd.core.exceptions import ProbeError, TransferError

        return isinstance(error, (ProbeError, TransferError, OSError))

    @property
    def target(self):
        if self.session is None:
            raise ToolError("请先连接探针和目标芯片")
        return self.session.target

    def _flash_regions(self):
        return [
            region
            for region in self.target.memory_map.regions
            if region.is_flash and region.alias is None and region.is_erasable and region.flash is not None
        ]

    def _region_name(self, region) -> str:
        if self.config and self.config.target.lower().startswith("nrf54l") and region.is_flash:
            return NRF54L_REGION_NAMES.get(region.start, region.name)
        return region.name

    def regions(self) -> list[Region]:
        return [
            Region(
                self._region_name(region),
                region.start,
                region.length,
                "flash" if region.is_flash else "ram" if region.is_ram else "device",
                region.is_readable,
                bool(region.flash is not None and region.is_erasable)
                if region.is_flash
                else region.is_writable,
                bool(region.is_flash and region.is_erasable and region.flash is not None),
                int(region.blocksize) if region.is_flash else 0,
            )
            for region in self.target.memory_map.regions
            if region.alias is None
        ]

    def info(self) -> dict:
        import pyocd

        target = self.target
        probe = self.session.probe
        return {
            "backend": f"pyOCD {pyocd.__version__}",
            "backend_id": self.config.backend,
            "target": target.part_number,
            "probe_type": self.config.probe_type,
            "probe_id": probe.unique_id,
            "probe_key": probe_key(self.config.probe_type, probe.unique_id),
            "probe": probe.description,
            "frequency": self.config.frequency,  # Requested; neither driver reports the clock it set.
            "actual_frequency": None,
            "transport_capabilities": _wire_protocols(probe),
            "connect_mode": self.config.connect_mode,
            "reset_type": self.config.reset_type,
            "state": target.get_state().name,
            "regions": [region.to_dict() for region in self.regions()],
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
            "svd": self._svd(),
        }

    def _svd(self) -> dict | None:
        """The SVD pyOCD ships for this target (docs/fault-api.md#来源), read by the window from the same zip."""
        import zipfile

        location = getattr(self.target, "_svd_location", None)
        member = getattr(location, "filename", None)
        if isinstance(member, zipfile.ZipExtFile) and str(member.name).lower().endswith(".svd"):
            return {"source": "pyocd", "name": str(member.name).rsplit("/", 1)[-1]}
        return None

    def erase_units(self, address: int, length: int) -> list[EraseUnit]:
        units = []
        end = address + length
        while address < end:
            region = self.target.memory_map.get_region_for_address(address)
            if region is None or not region.is_flash or not region.is_erasable or region.flash is None:
                raise ToolError(f"0x{address:08X} 不属于支持擦除的 Flash 区域")
            info = region.flash.get_sector_info(address)
            if info is None or info.size <= 0:
                raise ToolError(f"无法确定 0x{address:08X} 的擦除块大小")
            if info.base_addr < region.start or info.base_addr + info.size > region.end + 1:
                raise ToolError("擦除块跨越内存区域边界，当前算法不支持此操作")
            units.append(EraseUnit(info.base_addr, info.size, self._region_name(region)))
            address = info.base_addr + info.size
        return units

    def read(self, address: int, length: int) -> bytes:
        return bytes(self.target.read_memory_block8(address, length))

    def sample(self, reads: list[tuple[int, int]]) -> tuple[str, list[bytes]]:
        """CPU state at the start, then each read (docs/watch-api.md). DHCSR is queued, not read at once:
        the first block read sends it in the same batch, one USB round trip fewer per sample.

        A memory fault is reported as a ToolError (the address cannot be read), not as a lost
        transport. Either way the exception carries ``read_index``, the read that failed.
        """
        from pyocd.core.exceptions import TransferFaultError

        target = self.target
        dhcsr = target.read_memory(DHCSR, 32, now=False)
        data = []
        for index, (address, length) in enumerate(reads):
            try:
                data.append(bytes(target.read_memory_block8(address, length)))
            except TransferFaultError as exc:
                fault = getattr(exc, "fault_address", None)
                where = f"0x{fault:08X}" if isinstance(fault, int) else f"0x{address:08X} 起"
                error = ToolError(f"总线错误（{where}）")
                error.read_index = index
                raise error from exc
            except Exception as exc:
                exc.read_index = index
                raise
        return self._cpu_state(dhcsr() if callable(dhcsr) else dhcsr), data

    def _cpu_state(self, dhcsr: int) -> str:
        """The names of ``info.state``, decided the way pyOCD's CortexM.get_state does."""
        if dhcsr & S_RESET_ST:
            # Sticky: it means "reset since DHCSR was last read". Reset now only if no instruction ran.
            again = self.target.read32(DHCSR)
            if again & S_RESET_ST and not again & S_RETIRE_ST:
                return "RESET"
        if dhcsr & S_LOCKUP:
            return "LOCKUP"
        if dhcsr & S_SLEEP:
            return "SLEEPING"
        if dhcsr & S_HALT:
            return "HALTED"
        return "RUNNING"

    def halt(self) -> None:
        self.target.halt()

    def core_info(self) -> dict:
        from pyocd.coresight.core_ids import CoreArchitecture

        core = self.target.selected_core
        architecture = {
            CoreArchitecture.ARMv6M: "ARMv6-M",
            CoreArchitecture.ARMv7M: "ARMv7-M",
            CoreArchitecture.ARMv8M_BASE: "ARMv8-M Baseline",
            CoreArchitecture.ARMv8M_MAIN: "ARMv8-M Mainline",
        }.get(core.architecture, str(core.architecture))
        if architecture == "ARMv8-M Mainline" and tuple(core.architecture_version) >= (8, 1):
            architecture = "ARMv8.1-M Mainline"
        return {
            "name": core.name,
            "architecture": architecture,
            "security_extension": bool(getattr(core, "has_security_extension", False)),
            "fpu": bool(core.has_fpu),
        }

    def read_core_registers(self, names: list[str]) -> list[int]:
        return [int(value) for value in self.target.read_core_registers_raw(names)]

    def read_mmio(self, address: int, width: int) -> int:
        from pyocd.core.exceptions import TransferFaultError

        try:
            return int(self.target.read_memory(address, width))
        except TransferFaultError as exc:
            raise MmioFault() from exc

    def security_state(self) -> str | None:
        from pyocd.core.target import Target

        core = self.target.selected_core
        if not getattr(core, "has_security_extension", False):
            return None
        return "secure" if core.get_security_state() == Target.SecurityState.SECURE else "nonsecure"

    def _prepare_flash(self, ctx: OperationContext) -> None:
        """Give every flash algorithm page buffers it can really use.

        pyOCD 0.45–0.47 place the nRF54L15 buffers 4 bytes apart (spaced by the algorithm's 4-byte
        page, while pyOCD programs 4 KiB pages) and the nRF54LM20A buffers inside the algorithm stack.
        With double buffering, loading the next page then overwrites the page still being written.
        Such layouts move to page-aligned RAM after the algorithm workspace, as flash_daplink.bat did,
        keeping double buffering when two buffers fit. Valid layouts are left untouched.
        """
        memory_map = self.target.memory_map
        for region in memory_map.regions:
            flash = getattr(region, "flash", None) if region.is_flash and region.alias is None else None
            if flash is None or not flash.page_buffers:
                continue
            size = region.page_size
            algo = flash.flash_algo
            workspace = (
                algo["load_address"],
                max(
                    algo["load_address"] + len(algo["instructions"]) * 4,
                    algo.get("begin_stack", 0),
                    algo.get("static_base", 0),
                ),
            )
            buffers = list(flash.page_buffers)
            if _buffers_fit(buffers, size, workspace, memory_map):
                # pyOCD caches this flag in Flash.__init__; keep it in step with the list.
                flash.double_buffer_supported = len(buffers) > 1
                continue
            base = _align_up(max(buffers[0], workspace[1]), size)
            for count in dict.fromkeys((len(buffers), 1)):
                candidate = [base + index * size for index in range(count)]
                if _buffers_fit(candidate, size, workspace, memory_map):
                    flash.page_buffers = candidate
                    flash.double_buffer_supported = count > 1
                    layout = ", ".join(f"0x{address:08X}" for address in candidate)
                    ctx.log(
                        f"页缓冲兼容处理（{self._region_name(region)}）：原缓冲区相互重叠或占用算法栈，"
                        f"改为 {layout}（{'双' if count > 1 else '单'}缓冲）"
                    )
                    break
            else:
                raise ToolError(f"{self._region_name(region)} 的烧写页缓冲区无法安全放入目标 RAM，已阻止烧录")

    def gdb_server(self, port: int, local_only: bool, ctx: OperationContext):
        """pyOCD's GDB server on this session (docs/debug-api.md#pyocd-后端).

        The page buffers get the same fix as programming first, so GDB's ``load`` works too.
        """
        from daplink_tools.debug.gdb import require_free_port
        from daplink_tools.debug.pyocd_server import PyOcdGdbServer

        require_free_port(port, local_only)
        self._prepare_flash(ctx)
        return PyOcdGdbServer(self.session, port, local_only)

    def program(self, segments: tuple[Segment, ...], preserve: bool, ctx: OperationContext) -> None:
        from pyocd.flash.loader import MemoryLoader

        self.halt()
        self._prepare_flash(ctx)
        ctx.check_cancel()
        loader = MemoryLoader(
            self.session,
            chip_erase="sector",
            smart_flash=False,
            trust_crc=False,
            keep_unwritten=preserve,
            progress=lambda value: ctx.progress("擦写", value),
        )
        for segment in segments:
            loader.add_data(segment.address, segment.data)
        # pyOCD callbacks can run while an algorithm is in progress. Cancellation is checked
        # after commit returns, never by raising out of a flash algorithm callback.
        loader.commit()
        self.target.flush()

    def write_ram(self, address: int, data: bytes) -> None:
        self.target.write_memory_block8(address, data)
        self.target.flush()

    def _uses_nrf54l_rram(self) -> bool:
        from pyocd.target.builtin.target_nRF54L15 import NRF54L15
        from pyocd.target.builtin.target_nRF54LM20A import NRF54LM20A

        return isinstance(self.target, (NRF54L15, NRF54LM20A))

    def _erase_rram(self, units: list[EraseUnit], ctx: OperationContext) -> None:
        """Blank only the confirmed main RRAM pages on the built-in nRF54L targets.

        pyOCD 0.45.1 maps 4 KiB sectors but its EraseSector writes one 32-bit word.
        EraseChip uses RRAMC.ERASEALL, which also affects configuration memory.
        RRAM supports overwriting both bit values directly through ProgramPage.
        """
        region = self.target.memory_map.get_boot_memory()
        if (
            region is None
            or region.start != 0
            or not region.is_flash
            or not region.is_erasable
            or region.flash is None
            or region.page_size != 4096
            or not units
            or any(
                unit.size != region.page_size
                or unit.address % region.page_size
                or not region.contains_range(start=unit.address, length=unit.size)
                for unit in units
            )
        ):
            raise ToolError("擦除范围与 nRF54L 主 RRAM 页边界不符，已停止操作")
        ctx.check_cancel()
        self._prepare_flash(ctx)
        ctx.log(f"nRF54L 主 RRAM 擦除：复位并暂停，检查 {len(units)} 页，跳过空白页，不擦除配置区")
        state = self.control("reset_halt", self.config.reset_type)["state"]
        if state != "HALTED":
            raise ToolError(f"复位后目标未暂停（{state}），已停止擦除")
        flash = region.flash
        blank = b"\xff" * region.page_size
        started = False
        written = 0
        try:
            for index, unit in enumerate(units):
                ctx.check_cancel()
                data = self.read(unit.address, unit.size)
                if len(data) != unit.size:
                    raise ToolError(f"RRAM 页 0x{unit.address:08X} 读取不完整，已停止擦除")
                if data != blank:
                    if not started:
                        started = True
                        flash.init(flash.Operation.PROGRAM)
                    ctx.check_cancel()
                    flash.program_page(unit.address, blank)
                    written += 1
                ctx.progress("擦除", (index + 1) / len(units))
        finally:
            if started:
                flash.cleanup()
        self.target.flush()
        ctx.log(f"RRAM 已写入 {written} 页，跳过 {len(units) - written} 个空白页，开始读回查空")

    def erase(self, units: list[EraseUnit], ctx: OperationContext) -> None:
        if self._uses_nrf54l_rram():
            self._erase_rram(units, ctx)
            return
        self.halt()
        active = None  # Load and init the algorithm once per region, not once per sector.
        try:
            for index, unit in enumerate(units):
                ctx.check_cancel()
                flash = self.target.memory_map.get_region_for_address(unit.address).flash
                if flash is not active:
                    if active is not None:
                        active.cleanup()
                        active = None
                    flash.init(flash.Operation.ERASE)
                    active = flash
                flash.erase_sector(unit.address)
                ctx.progress("擦除", (index + 1) / len(units))
        finally:
            if active is not None:
                active.cleanup()
        self.target.flush()

    def erase_chip(self, ctx: OperationContext) -> None:
        regions = self._flash_regions()
        if not regions:
            raise ToolError("当前目标没有支持擦除的 Flash 区域")
        if self._uses_nrf54l_rram():
            units = [unit for region in regions for unit in self.erase_units(region.start, region.length)]
            self._erase_rram(units, ctx)
            return
        self.halt()
        for index, region in enumerate(regions):
            ctx.check_cancel()
            flash = region.flash
            if flash.is_erase_all_supported:
                try:
                    flash.init(flash.Operation.ERASE)
                    flash.erase_all()
                finally:
                    flash.cleanup()
            else:
                self.erase(self.erase_units(region.start, region.length), ctx)
            ctx.progress("全片擦除", (index + 1) / len(regions))
        self.target.flush()

    def control(self, action: str, reset_type: str) -> dict:
        from pyocd.core.target import Target

        reset = Target.ResetType[reset_type.upper()]
        if action == "halt":
            self.target.halt()
        elif action == "resume":
            self.target.resume()
        elif action == "reset":
            self.target.reset(reset)
        elif action == "reset_halt":
            self.target.reset_and_halt(reset)
        else:
            raise ToolError("未知的目标控制操作")
        self.target.flush()
        time.sleep(0.05)
        return {"action": action, "state": self.target.get_state().name}
