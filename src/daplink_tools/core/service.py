from __future__ import annotations

import base64
import hashlib
import uuid
from dataclasses import dataclass

from daplink_tools.backends.base import Backend
from daplink_tools.debug.gdb import GdbService
from daplink_tools.rtt.controller import RttController

from . import ownership
from .backup import load_backup
from .diagnostics import read_mmio, take_snapshot
from .images import image_specs, inspect_images, load_image, load_images
from .models import (
    MAX_TRANSFER,
    ConnectionConfig,
    EraseUnit,
    OperationContext,
    Region,
    Segment,
    ToolError,
    address_range,
    hex_bytes,
    number,
)
from .probes import DEFAULT_BACKEND, PROBE_SCHEMA
from .recovery import RECOVER_CONFIRMATION, recovery_target
from .sampler import WatchSampler

MAX_READ_RANGES = 256
# Commands that need the probe to themselves: RTT capture and the variable watch pause around them.
PAUSING_COMMANDS = {
    "execute",
    "control",
    "read",
    "read_ranges",
    "verify",
    "prepare",
    "core_snapshot",
    "read_mmio",
    "openocd_command",
}
OPENOCD_NOT_ACTIVE = "OPENOCD_NOT_ACTIVE"
RUNNING_STATES = {"RUNNING", "SLEEPING"}  # States read_ranges(halt=true) pauses and resumes afterwards.
EXECUTE_MESSAGES = {
    "program": "写入及逐字节读回校验通过",
    "write": "写入及逐字节读回校验通过",
    "restore": "恢复完成，逐字节读回校验通过",
}


def _flag(params: dict, key: str, default: bool = False) -> bool:
    """Never interpret a non-empty string such as "false" as permission to reset or run."""
    value = params.get(key, default)
    if not isinstance(value, bool):
        raise ToolError(f"{key} 须为 true 或 false")
    return value


def transport_lost(backend, error: Exception) -> bool:
    """Whether the probe or the backend process went away (each backend knows its own errors).

    A file a command reads or writes fails with an OSError that names it; that is not the probe.
    """
    if isinstance(error, OSError) and getattr(error, "filename", None) is not None:
        return False
    try:
        return bool(backend.is_transport_error(error))
    except Exception:
        return False


@dataclass(frozen=True)
class PreparedOperation:
    kind: str
    segments: tuple[Segment, ...] = ()
    units: tuple[EraseUnit, ...] = ()
    preserve: bool = True
    run_after: bool = False
    reset_before: bool = False
    recovery: ConnectionConfig | None = None


class OperationService:
    """Validates all requests and implements backend-independent workflows.

    Mutations are prepared against the live memory map and committed by a one-use token.
    No file is read again after the operator reviews its address ranges and SHA256.
    """

    def __init__(self, backend: Backend, emit=None):
        self.backend = backend
        self._prepared: dict[str, tuple[ConnectionConfig | None, PreparedOperation]] = {}
        self.rtt = RttController(backend, emit)
        self.watch = WatchSampler(backend, emit)
        self.gdb = GdbService(backend, emit)
        self.serial = None  # The worker's SerialManager, for flows with serial sources.

    def _require_connected(self) -> None:
        if not self.backend.connected:
            raise ToolError("请先连接目标设备")

    def _regions_for(self, address: int, length: int, write: bool = False) -> list[Region]:
        address, end = address_range(address, length)
        found = []
        while address < end:
            region = next((r for r in self.backend.regions() if r.start <= address < r.end), None)
            if region is None or region.kind not in {"flash", "ram"}:
                raise ToolError(f"0x{address:08X} 不属于支持的 Flash / RAM 区域；首版禁止外设寄存器访问")
            if write and region.kind == "flash" and not region.erasable:
                raise ToolError(
                    f"0x{address:08X} 位于不可擦除的配置区 {region.name}"
                    f"（0x{region.start:08X}–0x{region.end - 1:08X}），本工具不写入配置区。"
                    "如果镜像带有该段，请在构建时去掉，或改用 flash_daplink.bat 烧录。"
                )
            if not region.readable or (write and not region.writable):
                raise ToolError(f"区域 {region.name} 不支持本次操作")
            found.append(region)
            address = min(end, region.end)
        return found

    def _put_plan(self, operation: PreparedOperation, summary: dict) -> dict:
        self._prepared.clear()
        token = uuid.uuid4().hex
        # A fresh config object is created on every connect, including RTT's automatic
        # reattach to the same probe. Equal settings do not imply the same live session.
        self._prepared[token] = self.backend.config, operation
        return {"token": token, "kind": operation.kind, **summary}

    def prepare(self, params: dict) -> dict:
        self._prepared.clear()
        kind = params.get("kind")
        if kind == "recover":
            # Protected cores can reject a normal connection. No USB access until confirmed.
            connection = params.get("connection")
            if not isinstance(connection, dict):
                raise ToolError("Recover 需要明确指定探针和目标芯片")
            if not connection.get("target"):
                raise ToolError("Recover 需要明确指定目标芯片")
            config = ConnectionConfig.from_dict(connection)
            target = recovery_target(config)
            self._check_recovery(config)
            return self._put_plan(
                PreparedOperation(kind, recovery=config),
                {
                    "target": target,
                    "probe_id": config.probe_id,
                    "probe_type": config.probe_type,
                    "frequency": config.frequency,
                },
            )
        self._require_connected()
        if kind == "program":
            # One file, or several programmed together; overlapping images are refused (IMAGE_OVERLAP).
            image_set = load_images(image_specs(params))
            return self._plan_write(kind, image_set.segments, image_set.summary(), params, True)
        if kind == "write":
            address = number(params.get("address", ""), "写入地址")
            if params.get("path"):
                # Addressed file writes use raw BIN only; HEX/ELF carry their own addresses.
                if not params["path"].lower().endswith(".bin"):
                    raise ToolError("按地址写文件仅接受 BIN；HEX/ELF 请在固件下载页操作")
                image = load_image(params["path"], address)
                return self._plan_write(kind, image.segments, image.summary(), params, False)
            segments = (Segment(address, hex_bytes(params.get("data", ""))),)
            summary = {
                "name": "十六进制数据",
                "size": sum(len(s.data) for s in segments),
                "sha256": hashlib.sha256(b"".join(s.data for s in segments)).hexdigest(),
                "segments": [{"address": s.address, "length": len(s.data)} for s in segments],
            }
            return self._plan_write(kind, segments, summary, params, False)
        if kind == "restore":
            return self._plan_restore(params)
        if kind == "erase_range":
            address = number(params.get("address", ""), "擦除地址")
            length = number(params.get("length", ""), "擦除长度")
            self._regions_for(address, length)
            units = self.backend.erase_units(address, length)
        elif kind == "erase_all":
            regions = [r for r in self.backend.regions() if r.kind == "flash" and r.erasable]
            if not regions:
                raise ToolError("当前目标没有可擦除的 Flash")
            units = [unit for r in regions for unit in self.backend.erase_units(r.start, r.length)]
        else:
            raise ToolError("未知操作类型")
        return self._put_plan(
            PreparedOperation(kind, units=tuple(units)),
            {
                "erase_ranges": self._summarize_units(units),
                "erase_bytes": sum(u.size for u in units),
                "requested_address": params.get("address"),
                "requested_length": params.get("length"),
            },
        )

    def _plan_write(
        self, kind: str, segments: tuple[Segment, ...], summary: dict, params: dict, reset_before: bool
    ) -> dict:
        regions = [
            r
            for segment in segments
            for r in self._regions_for(segment.address, len(segment.data), write=True)
        ]
        if kind == "program" and any(r.kind != "flash" for r in regions):
            raise ToolError("固件下载仅支持 Flash 加载段；RAM 数据请使用按地址写入")
        if kind == "restore" and any(r.kind != "flash" for r in regions):
            raise ToolError("备份恢复只写入 Flash")
        if len({r.kind for r in regions}) != 1:
            raise ToolError("一次写入不能跨越 Flash 和 RAM")
        units = {
            unit.address: unit
            for segment in segments
            for unit in (
                self.backend.erase_units(segment.address, len(segment.data))
                if regions[0].kind == "flash"
                else []
            )
        }
        preserve = _flag(params, "preserve", True)
        operation = PreparedOperation(
            kind,
            tuple(segments),
            tuple(units.values()),
            preserve,
            _flag(params, "run_after"),
            _flag(params, "reset_before", reset_before),
        )
        return self._put_plan(
            operation,
            {
                **summary,
                "memory_kind": regions[0].kind,
                "preserve": preserve,
                "erase_ranges": self._summarize_units(list(units.values())),
                "erase_bytes": sum(u.size for u in units.values()),
                "run_after": operation.run_after,
                "reset_before": operation.reset_before,
            },
        )

    def _plan_restore(self, params: dict) -> dict:
        """Write chosen ranges of a backup back through the normal write path (docs/storage-api.md).

        The backup is checked completely and read once here; configuration ranges are refused by the
        same boundary as programming.
        """
        backup = load_backup(params.get("path", ""))
        chosen = params.get("ranges")
        if chosen is None:
            indices = [item.index for item in backup.ranges]
        else:
            if (
                not isinstance(chosen, list)
                or not chosen
                or any(isinstance(i, bool) or not isinstance(i, int) for i in chosen)
            ):
                raise ToolError("ranges 须为备份中各段的下标列表")
            if len(set(chosen)) != len(chosen) or any(not 0 <= i < len(backup.ranges) for i in chosen):
                raise ToolError(f"所选的段不存在：这份备份共有 {len(backup.ranges)} 段")
            indices = sorted(chosen)
        warnings = []
        source = str(backup.metadata["target"].get("id", ""))
        current = self.backend.config.target if self.backend.config else ""
        if source and current and source != current:
            warnings.append(
                {"code": "TARGET_MISMATCH", "message": f"备份来自目标 {source}，当前连接的是 {current}"}
            )
        selected = [backup.ranges[i] for i in indices]
        summary = {
            "name": backup.name,
            "format": backup.data_format,
            "sha256": backup.sha256,
            "metadata_sha256": backup.metadata_sha256,
            "backup": {key: backup.metadata[key] for key in ("created", "target", "probe", "note", "read")},
            "size": sum(item.length for item in selected),
            "segments": [item.to_dict() for item in selected],
            "skipped": [
                {**item.to_dict(), "reason": "not_selected"}
                for item in backup.ranges
                if item.index not in indices
            ],
            "warnings": warnings,
        }
        for entry in summary["skipped"]:
            entry.pop("sha256")
        segments = tuple(backup.segments[i] for i in indices)
        return self._plan_write("restore", segments, summary, params, False)

    @staticmethod
    def _summarize_units(units: list[EraseUnit]) -> list[dict]:
        ranges = []
        for unit in sorted(units, key=lambda u: u.address):
            if ranges and ranges[-1]["address"] + ranges[-1]["length"] == unit.address:
                ranges[-1]["length"] += unit.size
            else:
                ranges.append({"address": unit.address, "length": unit.size})
        return ranges

    def _read_chunks(
        self, address: int, length: int, ctx: OperationContext, phase: str, done: int = 0, total: int = 0
    ) -> bytes:
        """``done`` and ``total`` place this read inside a larger one, so progress runs once to 100%."""
        total = total or length
        data = bytearray()
        while len(data) < length:
            ctx.check_cancel()
            amount = min(4096, length - len(data))
            # Split at memory boundaries so a single transfer never spans a mapped gap.
            region = next(r for r in self.backend.regions() if r.start <= address + len(data) < r.end)
            amount = min(amount, region.end - (address + len(data)))
            chunk = self.backend.read(address + len(data), amount)
            if len(chunk) != amount:
                raise ToolError("后端返回的数据长度不完整")
            data.extend(chunk)
            ctx.progress(phase, (done + len(data)) / total)
        return bytes(data)

    def _verify(self, segments: tuple[Segment, ...], ctx: OperationContext) -> None:
        total, done = sum(len(segment.data) for segment in segments), 0
        for segment in segments:
            actual = self._read_chunks(segment.address, len(segment.data), ctx, "读回校验", done, total)
            done += len(actual)
            if actual != segment.data:
                index = next(i for i, pair in enumerate(zip(actual, segment.data)) if pair[0] != pair[1])
                raise ToolError(
                    f"校验失败：0x{segment.address + index:08X} 读回 0x{actual[index]:02X}，"
                    f"期望 0x{segment.data[index]:02X}",
                    code="VERIFY_MISMATCH",
                    details={
                        "address": segment.address + index,
                        "expected": segment.data[index],
                        "actual": actual[index],
                    },
                )

    def read_ranges(self, params: dict, ctx: OperationContext) -> dict:
        """Several ranges in one task (docs/storage-api.md): for backups and chip comparisons.

        With ``halt``, a running target is paused for the read and resumed afterwards, also when the read
        fails or is cancelled. A target that was not running is left as it was.
        """
        items = params.get("ranges")
        if not isinstance(items, list) or not 1 <= len(items) <= MAX_READ_RANGES:
            raise ToolError(f"读取范围须为 1 到 {MAX_READ_RANGES} 段")
        spans = []
        for item in items:
            if not isinstance(item, dict):
                raise ToolError("读取范围的每一项须包含 address 和 length")
            spans.append(
                address_range(number(item.get("address", ""), "地址"), number(item.get("length", ""), "长度"))
            )
        total = sum(end - address for address, end in spans)
        if total > MAX_TRANSFER:
            raise ToolError("读取总长度不能超过 16 MiB")
        ordered = sorted(spans)
        for (_, previous_end), (start, _) in zip(ordered, ordered[1:]):
            if start < previous_end:
                raise ToolError(
                    f"读取范围在 0x{start:08X} 重叠", code="RANGE_OVERLAP", details={"address": start}
                )
        regions = [self._regions_for(address, end - address) for address, end in spans]
        halt = _flag(params, "halt")
        state_before = str(self.backend.info().get("state", ""))
        halted = halt and state_before.upper() in RUNNING_STATES
        ranges, done = [], 0
        try:
            if halted:
                self.backend.halt()
            for (address, end), found in zip(spans, regions):
                data = self._read_chunks(address, end - address, ctx, "读取", done, total)
                done += len(data)
                ranges.append(
                    {
                        "address": address,
                        "length": end - address,
                        "regions": list(dict.fromkeys(region.name for region in found)),
                        "sha256": hashlib.sha256(data).hexdigest(),
                        "data": base64.b64encode(data).decode("ascii"),
                    }
                )
        except BaseException:
            if halted:
                try:
                    self.backend.control("resume", self.backend.config.reset_type)
                except Exception:
                    pass  # The read failure is the error to report.
            raise
        result = {"ranges": ranges, "size": total, "state_before": state_before, "halted": halted}
        if halted:
            try:
                self.backend.control("resume", self.backend.config.reset_type)
            except Exception as exc:
                result["warning"] = f"读取完成，但恢复运行失败：{exc}"
        try:
            result["state_after"] = str(self.backend.info().get("state", ""))
        except Exception:
            result["state_after"] = ""
        return result

    def _check_recovery(self, config: ConnectionConfig) -> None:
        if self.gdb.running or self.rtt.enabled or self.watch.active:
            raise ToolError("请先停止 GDB、RTT 采集和变量观察，再执行 Recover")
        if self.backend.connected and self.backend.config != config:
            raise ToolError("Recover 参数与当前连接不一致，请断开连接后重新选择目标")

    def _recover(self, params: dict, ctx: OperationContext) -> dict:
        plan = self._prepared.pop(params.get("token", ""), None)
        if plan is None or plan[0] is not self.backend.config or plan[1].recovery is None:
            raise ToolError("Recover 预览已失效，请重新确认")
        if params.get("confirmation") != RECOVER_CONFIRMATION:
            raise ToolError("未确认 Recover，未执行擦除")
        config = plan[1].recovery
        self._check_recovery(config)
        ctx.check_cancel()
        try:
            self.backend.recover(config, ctx)
            # ERASEALL cannot be cancelled. Finish verification even if a late cancel arrives.
            verify = OperationContext(emit=ctx.emit)
            regions = [r for r in self.backend.regions() if r.kind == "flash" and r.erasable]
            if len(regions) != 1 or regions[0].start != 0 or regions[0].length <= 0:
                raise ToolError("Recover 已执行，但无法确认主 RRAM 查空范围")
            self._verify_blank(0, regions[0].length, verify)
            return {"verified_bytes": regions[0].length, "connected": False}
        finally:
            self.backend.disconnect()

    def _verify_blank(self, start: int, length: int, ctx: OperationContext) -> None:
        actual = self._read_chunks(start, length, ctx, "擦除查空")
        bad = next((i for i, byte in enumerate(actual) if byte != 0xFF), None)
        if bad is not None:
            address = start + bad
            raise ToolError(
                f"擦除查空失败：0x{address:08X} 读回 0x{actual[bad]:02X}，期望 0xFF",
                code="ERASE_VERIFY_MISMATCH",
                details={"address": address, "expected": 0xFF, "actual": actual[bad]},
            )

    def execute(self, token: str, ctx: OperationContext, *, require_reset: bool = False) -> dict:
        self._require_connected()
        plan = self._prepared.pop(token, None)
        if plan is None or plan[0] is not self.backend.config:
            raise ToolError("操作预览已失效，请重新预览后执行")
        operation = plan[1]
        if operation.kind == "recover":
            raise ToolError("Recover 必须单独确认，不能通过普通擦除执行")
        ctx.check_cancel()
        self.backend.halt()
        try:
            if operation.reset_before:
                self.backend.control("reset_halt", self.backend.config.reset_type)
                ctx.check_cancel()
            if operation.kind in EXECUTE_MESSAGES:
                first = self._regions_for(operation.segments[0].address, len(operation.segments[0].data))[0]
                if first.kind == "flash":
                    self.backend.program(operation.segments, operation.preserve, ctx)
                else:
                    for segment in operation.segments:
                        for offset in range(0, len(segment.data), 4096):
                            ctx.check_cancel()
                            self.backend.write_ram(
                                segment.address + offset, segment.data[offset : offset + 4096]
                            )
                            ctx.progress(
                                "写入 RAM", min(offset + 4096, len(segment.data)) / len(segment.data)
                            )
                ctx.check_cancel()
                self._verify(operation.segments, ctx)
                result = {"message": EXECUTE_MESSAGES[operation.kind], "verified": True, "state": "HALTED"}
                if operation.run_after:
                    ctx.check_cancel()
                    try:
                        result.update(self.backend.control("reset", self.backend.config.reset_type))
                        result["message"] += "；已复位，状态已读取"
                    except Exception as exc:
                        if require_reset:
                            # Automated runs must keep the original failure and transport classification.
                            raise
                        result.update(message=f"写入校验通过，但复位/运行状态未确认：{exc}", warning=True)
                return result
            if operation.kind == "erase_all":
                self.backend.erase_chip(ctx)
            else:
                self.backend.erase(list(operation.units), ctx)
            for span in self._summarize_units(list(operation.units)):
                self._verify_blank(span["address"], span["length"], ctx)
            return {"message": "擦除完成，列出的 Flash 范围已读回查空；目标保持暂停", "state": "HALTED"}
        except BaseException:
            # A cancellation or transport failure must not start partially written firmware.
            try:
                self.backend.halt()
            except Exception:
                pass
            raise

    def dispatch(self, command: str, params: dict, ctx: OperationContext) -> dict:
        # While the GDB service runs its client owns the target (docs/debug-api.md#目标所有权).
        ownership.check(self.gdb.owner, command)
        if command.startswith("gdb_"):
            return self._gdb(command, params, ctx)
        if command.startswith("rtt_"):
            if command == "rtt_start":
                return self.rtt.start(params)
            if command == "rtt_stop":
                return self.rtt.stop()
            if command == "rtt_pause":
                return self.rtt.pause()
            if command == "rtt_resume":
                return self.rtt.resume()
            if command == "rtt_status":
                return self.rtt.status()
            if command == "rtt_record":
                return self.rtt.record(params)
            if command == "rtt_send":
                self._require_connected()
                return self.rtt.send(params)
            raise ToolError(f"不支持的 RTT 命令：{command}")
        if command.startswith("watch_"):
            return self._watch(command, params)
        if command in {"connect", "disconnect"}:
            self.gdb.stop("disconnect")
            self.rtt.stop(command)
            self.watch.stop(command)
        pausing = command in PAUSING_COMMANDS and not (
            command == "prepare" and params.get("kind") == "recover"
        )
        suspended = self.rtt.suspend_operation() if pausing else False
        watching = self.watch.suspend_operation() if pausing else False
        success = False
        try:
            result = self._dispatch(command, params, ctx)
            success = True
            return result
        finally:
            self.rtt.operation_finished(suspended, success)
            self.watch.operation_finished(watching, success, command)

    def _gdb(self, command: str, params: dict, ctx: OperationContext) -> dict:
        if command == "gdb_status":
            return self.gdb.status()
        if command == "gdb_stop":
            return self.gdb.stop("user", read_state=True)
        if command == "gdb_start":
            self._require_connected()
            self._prepared.clear()  # The debugger can change memory or restart the target session.
            watch = {**self.watch.status(), "enabled": self.watch.active}  # Paused counts as in use.
            return self.gdb.start(params, ctx, {"rtt": self.rtt.status(), "watch": watch})
        raise ToolError(f"不支持的 GDB 服务命令：{command}")

    def flow_run(self, params: dict, ctx: OperationContext) -> dict:
        """Run a flow; its outcome is the report, not an error (docs/flow-api.md#运行-flow_run)."""
        import os

        from daplink_tools.flow.host import WorkerFlowHost
        from daplink_tools.flow.runner import FlowRunner

        if not isinstance(params, dict):
            raise ToolError("flow_run 的参数须为对象")
        unknown = sorted(set(params) - {"flow", "base_dir", "report_dir", "ports"})
        if unknown:
            raise ToolError(f"未知的 flow_run 参数：{'、'.join(unknown)}")
        base_dir = params.get("base_dir")
        if not isinstance(base_dir, str) or not os.path.isabs(base_dir) or not os.path.isdir(base_dir):
            raise ToolError("base_dir 须为已存在目录的绝对路径")
        report_dir = params.get("report_dir")
        if not isinstance(report_dir, str) or not report_dir.strip():
            raise ToolError("请指定报告目录 report_dir")
        ports = params.get("ports") or {}
        if not isinstance(ports, dict) or any(
            not isinstance(key, str) or not isinstance(value, str) or not value.strip()
            for key, value in ports.items()
        ):
            raise ToolError("ports 须为“来源名: 端口名”的对象")
        host = WorkerFlowHost(self, ctx, transport_lost, ports)
        runner = FlowRunner(params.get("flow"), host, base_dir=base_dir, report_dir=report_dir, emit=ctx.emit)
        sources = runner.flow["sources"]
        bad = sorted(name for name in ports if (sources.get(name) or {}).get("kind") != "serial")
        if bad:
            raise ToolError(f"ports 中的 {'、'.join(bad)} 不是流程的串口来源")
        self._require_connected()
        report = runner.run()
        if (report.get("reason") or {}).get("code") == "FLOW_TRANSPORT_ERROR":
            # As for a single command: the session is gone (the worker reports connected: false).
            self.connection_lost()
            try:
                self.backend.disconnect()
            except Exception:
                pass
        return report

    def _discover(self, params: dict) -> dict:
        """Probes and drivers; with the OpenOCD backend available, ``openocd.executable`` names its program."""
        openocd = params.get("openocd") if isinstance(params, dict) else None
        if openocd is not None and not isinstance(openocd, dict):
            raise ToolError("discover 的 openocd 参数须为对象")
        executable = (openocd or {}).get("executable") or ""
        if not isinstance(executable, str):
            raise ToolError("OpenOCD 程序路径须为文本")
        if getattr(self.backend, "openocd", None) is not None:  # The worker's router (backends/router.py)
            return self.backend.discover(executable.strip())
        return self.backend.discover()

    def _openocd_command(self, params: dict) -> dict:
        """One console command (docs/debug-api.md#控制台-openocd_command); also while GDB has the target."""
        console = getattr(self.backend, "console", None)
        if console is None or not self.backend.connected:
            raise ToolError("当前没有通过 OpenOCD 连接", code=OPENOCD_NOT_ACTIVE)
        self._prepared.clear()
        return console(params.get("command") if isinstance(params, dict) else None)

    def connection_lost(self) -> None:
        """The probe or the backend went away under a command: the GDB service ends first."""
        self._prepared.clear()
        if self.gdb.running:
            try:
                self.gdb.stop("transport_error")
            except Exception:
                pass

    def _watch(self, command: str, params: dict) -> dict:
        if command == "watch_start":
            return self.watch.start(params)
        if command == "watch_pause":
            return self.watch.pause()
        if command == "watch_resume":
            return self.watch.resume()
        if command == "watch_stop":
            return self.watch.stop()
        if command == "watch_status":
            return self.watch.status()
        raise ToolError(f"不支持的变量观察命令：{command}")

    # --- the worker's idle loop: RTT capture and the variable watch, whichever is due first ---------

    def wait_timeout(self) -> float | None:
        timeouts = (self.rtt.wait_timeout(), self.watch.wait_timeout(), self.gdb.wait_timeout())
        due = [t for t in timeouts if t is not None]
        return min(due) if due else None

    def poll(self) -> None:
        self.gdb.poll()  # Returns at once unless its 200 ms are up; RTT and the watch are stopped then.
        rtt, watch = self.rtt.wait_timeout(), self.watch.wait_timeout()
        pollers = [self.rtt, self.watch]
        if watch is not None and (rtt is None or watch < rtt):
            pollers.reverse()
        for poller in pollers:  # Each returns at once when it is not due.
            poller.poll()

    def shutdown(self) -> None:
        try:
            self.gdb.shutdown()
            self.watch.shutdown()
        finally:
            self.rtt.shutdown()

    def _dispatch(self, command: str, params: dict, ctx: OperationContext) -> dict:
        if command == "discover":
            found = self._discover(params)
            return {
                "probe_schema": PROBE_SCHEMA,
                "backend": DEFAULT_BACKEND,
                "probes": found["probes"],
                "drivers": found["drivers"],
                "targets": self.backend.targets(),
            }
        if command == "inspect":
            return inspect_images(image_specs(params))
        if command == "connect":
            self._prepared.clear()
            return self.backend.connect(ConnectionConfig.from_dict(params))
        if command == "disconnect":
            self._prepared.clear()
            self.backend.disconnect()
            return {"connected": False}
        if command == "prepare":
            return self.prepare(params)
        if command == "recover":
            return self._recover(params, ctx)
        if command == "discard":
            self._prepared.clear()
            return {}
        if command == "flow_run":
            return self.flow_run(params, ctx)
        if command == "openocd_command":
            return self._openocd_command(params)
        self._require_connected()
        if command == "execute":
            return self.execute(params.get("token", ""), ctx, require_reset=_flag(params, "require_reset"))
        if command == "info":
            return self.backend.info()
        if command == "read":
            address, length = (
                number(params.get("address", ""), "地址"),
                number(params.get("length", ""), "长度"),
            )
            self._regions_for(address, length)
            data = self._read_chunks(address, length, ctx, "读取")
            return {
                "address": address,
                "length": length,
                "data": base64.b64encode(data).decode("ascii"),
                "sha256": hashlib.sha256(data).hexdigest(),
            }
        if command == "read_ranges":
            return self.read_ranges(params, ctx)
        if command == "core_snapshot":
            return take_snapshot(self.backend, params, ctx)
        if command == "read_mmio":
            return read_mmio(self.backend, params, ctx)
        if command == "verify":
            image_set = load_images(image_specs(params))
            for segment in image_set.segments:
                self._regions_for(segment.address, len(segment.data))
            self._verify(image_set.segments, ctx)
            return {"message": "固件逐字节读回校验通过", **image_set.summary()}
        if command == "control":
            self._prepared.clear()
            action = params.get("action", "")
            return self.backend.control(action, self.backend.config.reset_type)
        raise ToolError(f"不支持的命令：{command}")
