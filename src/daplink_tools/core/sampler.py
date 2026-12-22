"""Periodic reads of memory ranges for the variable watch (docs/watch-api.md#采样-watch_start).

Driven only by the worker's hardware thread, like the RTT controller: ``poll`` runs while the request
queue is idle and ``wait_timeout`` says when it is next due. Only bytes are read here; types and values
belong to the window (core/watch.py).
"""

from __future__ import annotations

import base64
import time
from datetime import datetime
from typing import Callable

from daplink_tools.backends.base import Backend

from .models import Region, ToolError, number

MAX_RANGES = 64
MAX_RANGE_BYTES = 1024
MAX_TOTAL_BYTES = 4096
MIN_INTERVAL_MS, MAX_INTERVAL_MS, DEFAULT_INTERVAL_MS = 10, 60000, 100
MERGE_GAP = 32  # Reading a few dozen bytes more costs far less than another USB round trip.
ALIGN = 4
BATCH_SECONDS = 0.1  # One watch_data event carries at most this much sampling.
CHECK_SECONDS = 1.0  # While waiting for the connection to come back.
EPSILON = 1e-6  # Times computed two ways may differ in the last bit; due is due.
READ_FAILED = "WATCH_READ_FAILED"


def plan_reads(
    ranges: list[tuple[int, int]], regions: list[Region]
) -> tuple[list[tuple[int, int]], list[tuple[int, int, int]]]:
    """The reads that cover ``ranges``, and where each range sits in them.

    Each range must lie in one readable Flash or RAM region. Ranges of the same region closer than
    MERGE_GAP bytes share a read, which is then widened to 4-byte alignment inside the region. Returns
    ``reads`` as (address, length) in address order and, per range, (read index, offset, length).
    """
    owners = []
    for number_, (address, length) in enumerate(ranges, 1):
        region = next((r for r in regions if r.start <= address and address + length <= r.end), None)
        if region is None or region.kind not in {"flash", "ram"} or not region.readable:
            raise ToolError(
                f"第 {number_} 段 0x{address:08X}（{length} 字节）不在同一个 Flash / RAM 区域内；"
                "外设寄存器的读取可能有副作用，不在这里采样"
            )
        owners.append(region)
    spans: list[list] = []  # [start, end, region]
    where = [0] * len(ranges)
    for index in sorted(range(len(ranges)), key=lambda i: (owners[i].start, ranges[i][0])):
        address, length = ranges[index]
        if spans and spans[-1][2] is owners[index] and address - spans[-1][1] <= MERGE_GAP:
            spans[-1][1] = max(spans[-1][1], address + length)
        else:
            spans.append([address, address + length, owners[index]])
        where[index] = len(spans) - 1
    reads = []
    for start, end, region in spans:
        start = max(region.start, start - start % ALIGN)
        end = min(region.end, end + (-end) % ALIGN)
        reads.append((start, end - start))
    plan = [(where[i], address - reads[where[i]][0], length) for i, (address, length) in enumerate(ranges)]
    return reads, plan


def parse_ranges(params: dict) -> tuple[list[tuple[int, int]], int]:
    """``ranges`` and ``interval_ms`` of watch_start, checked against the limits of the contract."""
    entries = params.get("ranges")
    if not isinstance(entries, list) or not 1 <= len(entries) <= MAX_RANGES:
        raise ToolError(f"ranges 必须是 1–{MAX_RANGES} 段")
    ranges = []
    for number_, entry in enumerate(entries, 1):
        if not isinstance(entry, dict):
            raise ToolError(f"第 {number_} 段必须包含 address 和 length")
        address = number(entry.get("address", ""), f"第 {number_} 段地址")
        length = number(entry.get("length", ""), f"第 {number_} 段长度")
        if not 1 <= length <= MAX_RANGE_BYTES:
            raise ToolError(f"第 {number_} 段长度必须在 1 到 {MAX_RANGE_BYTES} 字节之间")
        if address + length > 1 << 32:
            raise ToolError(f"第 {number_} 段超过 32 位地址空间")
        ranges.append((address, length))
    total = sum(length for _, length in ranges)
    if total > MAX_TOTAL_BYTES:
        raise ToolError(f"各段合计 {total} 字节，超过 {MAX_TOTAL_BYTES} 字节的上限")
    interval = number(params.get("interval_ms", DEFAULT_INTERVAL_MS), "采样周期")
    if not MIN_INTERVAL_MS <= interval <= MAX_INTERVAL_MS:
        raise ToolError(f"采样周期必须在 {MIN_INTERVAL_MS} 到 {MAX_INTERVAL_MS} 毫秒之间")
    return ranges, interval


def _reason(exc: Exception) -> str:
    return str(exc) or type(exc).__name__


class WatchSampler:
    """One watch at a time: running, paused, waiting for the connection, in error, or stopped.

    ``clock`` (monotonic seconds) and ``wall`` (an aware datetime) are injectable for tests. Samples are
    held back for at most BATCH_SECONDS and leave as one ``watch_data`` event; every state change
    sends what is held first, so data and states arrive in order.
    """

    def __init__(
        self,
        backend: Backend,
        emit: Callable[[dict], None] | None = None,
        clock: Callable[[], float] = time.monotonic,
        wall: Callable[[], datetime] | None = None,
    ):
        self.backend, self.emit, self.clock = backend, emit or (lambda event: None), clock
        self.wall = wall or (lambda: datetime.now().astimezone())
        self._streams = 0
        self.stream_id = ""
        self.state, self.reason, self.error, self.details = "stopped", "", "", None
        self.interval_ms = DEFAULT_INTERVAL_MS
        self.ranges: list[tuple[int, int]] = []
        self.reads: list[tuple[int, int]] = []
        self._plan: list[tuple[int, int, int]] = []
        self.samples = self.missed = 0
        self.started = ""
        self.last_t = 0.0
        self._t0 = 0.0
        self._anchor = 0.0  # The schedule: slot n is due at anchor + n * interval.
        self._slot = 0
        self._check_at = 0.0
        self._pending: list[dict] = []
        self._flush_at: float | None = None

    @property
    def active(self) -> bool:
        return self.state != "stopped"

    def status(self) -> dict:
        out = {
            "stream_id": self.stream_id,
            "state": self.state,
            "reason": self.reason,
            "interval_ms": self.interval_ms,
            "ranges": len(self.ranges),
            "bytes": sum(length for _, length in self.ranges),
            "samples": self.samples,
            "missed": self.missed,
            "started": self.started,
            "last_t": round(self.last_t, 4),
        }
        if self.error:
            out["error"] = self.error
        if self.details:
            out["details"] = self.details
        return out

    # --- commands -------------------------------------------------------------------------------

    def start(self, params: dict) -> dict:
        if not self.backend.connected:
            raise ToolError("请先连接目标")
        ranges, interval = parse_ranges(params)
        reads, plan = plan_reads(ranges, self.backend.regions())
        # Sample 0 is read before the current watch is touched: if it fails, that one carries on.
        wall = self.wall()
        start = self.clock()
        try:
            cpu, chunks = self.backend.sample(reads)
        except Exception as exc:
            raise self._first_failure(exc, ranges, plan) from exc
        end = self.clock()
        if self.active:
            self.stop("replaced")
        self._streams += 1
        self.stream_id = f"watch-{self._streams}"
        self.ranges, self.reads, self._plan, self.interval_ms = ranges, reads, plan, interval
        self.samples = self.missed = 0
        self.started = wall.isoformat(timespec="milliseconds")
        self._t0, self.last_t = start, 0.0
        self._anchor, self._slot = start, 0
        self._set("running", "started")
        self._slot = 1
        self._record(start, end, cpu, chunks)
        return {**self.status(), "reads": [{"address": a, "length": n} for a, n in reads]}

    def pause(self, reason: str = "user") -> dict:
        self._require_active()
        if (self.state, self.reason) != ("paused", reason):
            self._set("paused", reason)
        return self.status()

    def resume(self, reason: str = "user") -> dict:
        self._require_active()
        if self.state != "running":
            self._continue(reason)
        return self.status()

    def stop(self, reason: str = "user") -> dict:
        if self.active:
            self._set("stopped", reason)
        return self.status()

    def shutdown(self) -> None:
        self.stop("shutdown")

    def _require_active(self) -> None:
        if not self.active:
            raise ToolError("没有进行中的变量观察")

    # --- around other commands ------------------------------------------------------------------

    def suspend_operation(self) -> bool:
        """Pause for a command that needs the probe; True when ``operation_finished`` should resume."""
        if self.state in {"running", "waiting"}:
            self._set("paused", "operation")
            return True
        return False

    def operation_finished(self, suspended: bool, success: bool, command: str = "") -> None:
        if success and command == "execute" and self.active:
            # The firmware or data may have changed, and with it the addresses: the window decides.
            self._set("paused", "target_written")
        elif suspended and success:
            self._continue("operation_complete")
        elif suspended:
            self._set("paused", "operation_failed", "任务失败或被取消，采样保持暂停")

    def _continue(self, reason: str) -> None:
        if not self.backend.connected:
            self._lose(self.error if self.state == "waiting" and self.error else "连接已断开")
            return
        self._anchor, self._slot = self.clock(), 0  # Due now; the time paused is not counted as missed.
        self._set("running", reason)

    # --- the worker's idle loop -----------------------------------------------------------------

    def wait_timeout(self) -> float | None:
        due = []
        if self._pending and self._flush_at is not None:
            due.append(self._flush_at)
        if self.state == "running":
            due.append(self._due())
        elif self.state == "waiting":
            due.append(self._check_at)
        return max(0.0, min(due) - self.clock()) if due else None

    def poll(self) -> None:
        now = self.clock()
        if self._pending and self._flush_at is not None and now + EPSILON >= self._flush_at:
            self._flush()
        if self.state == "waiting":
            if now + EPSILON >= self._check_at:
                self._check_at = now + CHECK_SECONDS
                if self.backend.connected:  # Only RTT reconnects; the watch follows it.
                    self._continue("reconnected")
            return
        if self.state != "running" or now + EPSILON < self._due():
            return
        if not self.backend.connected:
            self._lose("连接已断开")
            return
        late = int((now - self._due() + EPSILON) // (self.interval_ms / 1000))
        if late > 0:  # Whole periods that passed without a read are skipped, not made up.
            self.missed += late
            self._slot += late
        start = self.clock()
        try:
            cpu, chunks = self.backend.sample(self.reads)
        except Exception as exc:
            self._failed(exc)
            return
        end = self.clock()
        self._slot += 1
        self._record(start, end, cpu, chunks)
        if self._flush_at is not None and end + EPSILON >= self._flush_at:
            self._flush()

    def _due(self) -> float:
        return self._anchor + self._slot * self.interval_ms / 1000

    def _record(self, start: float, end: float, cpu: str, chunks: list[bytes]) -> None:
        data = b"".join(chunks[read][offset : offset + length] for read, offset, length in self._plan)
        self.last_t = start - self._t0
        self._pending.append(
            {
                "seq": self.samples,
                "t": round(self.last_t, 4),
                "span_ms": round((end - start) * 1000, 1),
                "cpu": cpu,
                "data": base64.b64encode(data).decode("ascii"),
            }
        )
        self.samples += 1
        if self._flush_at is None:
            # A period of 100 ms or more sends each sample on its own.
            self._flush_at = start + (BATCH_SECONDS if self.interval_ms < BATCH_SECONDS * 1000 else 0.0)

    def _flush(self) -> None:
        if self._pending:
            event = {"event": "watch_data", "stream_id": self.stream_id, "missed": self.missed}
            self.emit({**event, "samples": self._pending})
            self._pending = []
        self._flush_at = None

    def _set(self, state: str, reason: str, error: str = "", details: dict | None = None) -> None:
        self._flush()
        self.state, self.reason, self.error, self.details = state, reason, error, details
        self.emit({"event": "watch_state", **self.status(), "connected": bool(self.backend.connected)})

    def _lose(self, error: str) -> None:
        self._check_at = self.clock() + CHECK_SECONDS
        self._set("waiting", "transport_lost", error)

    def _is_transport(self, exc: Exception) -> bool:
        return not isinstance(exc, ToolError) and self.backend.is_transport_error(exc)

    def _drop_session(self) -> None:
        # Like the RTT capture and the worker: a lost transport invalidates the session.
        try:
            self.backend.disconnect()
        except Exception:
            pass

    def _failed(self, exc: Exception) -> None:
        index = getattr(exc, "read_index", 0)
        address, length = self.reads[index] if 0 <= index < len(self.reads) else self.reads[0]
        if self._is_transport(exc):
            self._drop_session()
            self._lose(_reason(exc))
            return
        self._set(
            "error",
            "read_failed",
            f"读取 0x{address:08X}（{length} 字节）失败：{_reason(exc)}",
            {"address": address, "length": length},
        )

    def _first_failure(self, exc: Exception, ranges: list[tuple[int, int]], plan) -> ToolError:
        read = getattr(exc, "read_index", 0)
        first = next((i for i, (index, _, _) in enumerate(plan) if index == read), 0)
        address = ranges[first][0]
        if self._is_transport(exc):
            self._drop_session()
        return ToolError(
            f"第 {first + 1} 段 0x{address:08X} 读取失败，未开始采样：{_reason(exc)}",
            code=READ_FAILED,
            details={"index": first, "address": address},
        )
