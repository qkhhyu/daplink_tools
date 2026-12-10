from __future__ import annotations

import time
from tempfile import TemporaryDirectory

from daplink_tools.core.models import (
    ConnectionConfig,
    EraseUnit,
    OperationContext,
    Region,
    Segment,
    ToolError,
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
            self.session, self.config = session, config
            return self.info()
        except BaseException:
            self.session, self.config = None, None
            session.close()
            raise

    def disconnect(self) -> None:
        session, self.session = self.session, None
        self.config = None
        if session is not None:
            session.close()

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

    def regions(self) -> list[Region]:
        return [
            Region(
                region.name,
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
            "state": target.get_state().name,
            "regions": [region.to_dict() for region in self.regions()],
            "capabilities": ["program", "verify", "read", "write", "erase_range", "erase_all", "control"],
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
            units.append(EraseUnit(info.base_addr, info.size, region.name))
            address = info.base_addr + info.size
        return units

    def read(self, address: int, length: int) -> bytes:
        return bytes(self.target.read_memory_block8(address, length))

    def halt(self) -> None:
        self.target.halt()

    def _prepare_flash(self, ctx: OperationContext) -> None:
        """Avoid overlapping nRF54L15 double buffers without guessing a new RAM layout."""
        if self.config.target != "nrf54l":
            return
        for region in self._flash_regions():
            flash = region.flash
            buffers = list(flash.page_buffers)
            if len(buffers) < 2:
                # pyOCD caches this flag in Flash.__init__; changing page_buffers
                # alone does not update the builder's programming strategy.
                flash.double_buffer_supported = False
                continue
            size = region.page_size
            if any(abs(b - a) < size for i, a in enumerate(buffers) for b in buffers[i + 1 :]):
                first = buffers[0]
                ram = self.target.memory_map.get_region_for_address(first)
                algo_end = flash.flash_algo["load_address"] + len(flash.flash_algo["instructions"]) * 4
                workspace_end = max(algo_end, flash.flash_algo.get("begin_stack", 0))
                if ram is None or not ram.is_ram or first + size > ram.end + 1 or first < workspace_end:
                    raise ToolError("nRF54L 页缓冲区无法安全容纳完整页，已阻止烧录")
                flash.page_buffers = [first]
                flash.double_buffer_supported = False
                ctx.log("nRF54L 兼容处理：检测到重叠双页缓冲，改用单缓冲烧录")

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
        for index, unit in enumerate(units):
            ctx.check_cancel()
            flash = self.target.memory_map.get_region_for_address(unit.address).flash
            try:
                flash.init(flash.Operation.ERASE)
                flash.erase_sector(unit.address)
            finally:
                flash.cleanup()
            ctx.progress("擦除", (index + 1) / len(units))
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
