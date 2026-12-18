from __future__ import annotations

import time
import traceback
from tempfile import TemporaryDirectory

from daplink_tools.core.models import (
    ConnectionConfig,
    EraseUnit,
    OperationContext,
    Region,
    Segment,
    ToolError,
)

# nRF54L series: pyOCD names both memories "flash"; show what they are.
NRF54L_REGION_NAMES = {0x00000000: "RRAM", 0x00FFD000: "UICR"}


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


class PyOcdBackend:
    """Owns one pyOCD session. Only the worker's operation thread calls this adapter."""

    def __init__(self):
        self.session = None
        self.config: ConnectionConfig | None = None
        self._project_dir = TemporaryDirectory(prefix="daplink-pyocd-")

    @property
    def connected(self) -> bool:
        return self.session is not None

    @staticmethod
    def discover() -> list[dict]:
        from pyocd.probe.aggregator import DebugProbeAggregator

        return [
            {"id": probe.unique_id, "description": probe.description}
            for probe in DebugProbeAggregator.get_all_connected_probes("cmsisdap:")
        ]

    @staticmethod
    def targets() -> list[str]:
        from pyocd.target import TARGET

        return sorted(TARGET)

    def connect(self, config: ConnectionConfig) -> dict:
        from pyocd.core.session import Session
        from pyocd.probe.aggregator import DebugProbeAggregator

        self.disconnect()
        probes = [
            probe
            for probe in DebugProbeAggregator.get_all_connected_probes("cmsisdap:")
            if probe.unique_id == config.probe_id
        ]
        if len(probes) != 1:
            raise ToolError("所选 CMSIS-DAP 探针已拔出或序列号不唯一，请刷新")
        options = {
            "target_override": config.target,
            "frequency": config.frequency,
            "connect_mode": config.connect_mode,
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
        if config.pack:
            options["pack"] = [config.pack]
        session = Session(probes[0], auto_open=False, options=options)
        try:
            session.open()
        except Exception as exc:
            traceback.print_exc()  # stderr reaches the UI log as diagnostics
            self._close_quietly(session)
            raise ToolError(_connect_failure(exc)) from exc
        except BaseException:
            self._close_quietly(session)
            raise
        self.session, self.config = session, config
        try:
            return self.info()
        except BaseException:
            self.disconnect()
            raise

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
        return {
            "backend": f"pyOCD {pyocd.__version__}",
            "target": target.part_number,
            "probe_id": self.session.probe.unique_id,
            "probe": self.session.probe.description,
            "frequency": self.config.frequency,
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
                "control",
                "rtt",
            ],
        }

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

    def halt(self) -> None:
        self.target.halt()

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

    def erase(self, units: list[EraseUnit], ctx: OperationContext) -> None:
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
        self.halt()
        regions = self._flash_regions()
        if not regions:
            raise ToolError("当前目标没有支持擦除的 Flash 区域")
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
