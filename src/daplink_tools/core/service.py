from __future__ import annotations

import base64
import hashlib
import uuid
from dataclasses import dataclass

from daplink_tools.backends.base import Backend
from daplink_tools.rtt.controller import RttController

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
}
RUNNING_STATES = {"RUNNING", "SLEEPING"}  # States read_ranges(halt=true) pauses and resumes afterwards.
EXECUTE_MESSAGES = {
    "program": "写入及逐字节读回校验通过",
    "write": "写入及逐字节读回校验通过",
    "restore": "恢复完成，逐字节读回校验通过",
}


@dataclass(frozen=True)
class PreparedOperation:
    kind: str
    segments: tuple[Segment, ...] = ()
    units: tuple[EraseUnit, ...] = ()
    preserve: bool = True
    run_after: bool = False
    reset_before: bool = False


class OperationService:
    """Validates all requests and implements backend-independent workflows.

    Mutations are prepared against the live memory map and committed by a one-use token.
    No file is read again after the operator reviews its address ranges and SHA256.
    """

    def __init__(self, backend: Backend, emit=None):
        self.backend = backend
        self._prepared: dict[str, PreparedOperation] = {}
        self.rtt = RttController(backend, emit)
        self.watch = WatchSampler(backend, emit)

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
        self._prepared[token] = operation
        return {"token": token, "kind": operation.kind, **summary}

    def prepare(self, params: dict) -> dict:
        self._require_connected()
        self._prepared.clear()
        kind = params.get("kind")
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
        preserve = bool(params.get("preserve", True))
        operation = PreparedOperation(
            kind,
            tuple(segments),
            tuple(units.values()),
            preserve,
            bool(params.get("run_after", False)),
            bool(params.get("reset_before", reset_before)),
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
        state_before = str(self.backend.info().get("state", ""))
        halted = bool(params.get("halt", False)) and state_before.upper() in RUNNING_STATES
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

    def execute(self, token: str, ctx: OperationContext) -> dict:
        self._require_connected()
        operation = self._prepared.pop(token, None)
        if operation is None:
            raise ToolError("操作预览已失效，请重新预览后执行")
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
                    try:
                        result.update(self.backend.control("reset", self.backend.config.reset_type))
                        result["message"] += "；已复位，状态已读取"
                    except Exception as exc:
                        result.update(message=f"写入校验通过，但复位/运行状态未确认：{exc}", warning=True)
                return result
            if operation.kind == "erase_all":
                self.backend.erase_chip(ctx)
            else:
                self.backend.erase(list(operation.units), ctx)
            for span in self._summarize_units(list(operation.units)):
                actual = self._read_chunks(span["address"], span["length"], ctx, "擦除查空")
                bad = next((i for i, byte in enumerate(actual) if byte != 0xFF), None)
                if bad is not None:
                    raise ToolError(f"擦除查空失败：0x{span['address'] + bad:08X} 非 0xFF")
            return {"message": "擦除完成，列出的 Flash 范围已读回查空；目标保持暂停", "state": "HALTED"}
        except BaseException:
            # A cancellation or transport failure must not start partially written firmware.
            try:
                self.backend.halt()
            except Exception:
                pass
            raise

    def dispatch(self, command: str, params: dict, ctx: OperationContext) -> dict:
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
            self.rtt.stop(command)
            self.watch.stop(command)
        pausing = command in PAUSING_COMMANDS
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
        due = [t for t in (self.rtt.wait_timeout(), self.watch.wait_timeout()) if t is not None]
        return min(due) if due else None

    def poll(self) -> None:
        rtt, watch = self.rtt.wait_timeout(), self.watch.wait_timeout()
        pollers = [self.rtt, self.watch]
        if watch is not None and (rtt is None or watch < rtt):
            pollers.reverse()
        for poller in pollers:  # Each returns at once when it is not due.
            poller.poll()

    def shutdown(self) -> None:
        try:
            self.watch.shutdown()
        finally:
            self.rtt.shutdown()

    def _dispatch(self, command: str, params: dict, ctx: OperationContext) -> dict:
        if command == "discover":
            found = self.backend.discover()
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
        if command == "discard":
            self._prepared.clear()
            return {}
        self._require_connected()
        if command == "execute":
            return self.execute(params.get("token", ""), ctx)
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
