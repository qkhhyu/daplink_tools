"""Byte comparison of two memory sources (docs/storage-api.md, "比对与差异分页").

A source is a firmware file, a backup or a chip snapshot that ``read_ranges`` returned. The comparison
runs in the caller's process (the window runs it in a background thread) and keeps both sides, so pages
of differences and byte windows are served without asking the worker again.
"""

from __future__ import annotations

import base64
import hashlib
import re
from array import array
from bisect import bisect_right
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from .backup import load_backup
from .images import load_image
from .models import Segment, ToolError

MERGE_GAP = 16  # What the window uses; the API default is exact runs.
MAX_MERGE_GAP = 4096
RUN_LIMIT = 1_000_000
PAGE_LIMIT = 1000
WINDOW_LIMIT = 4096
BLOCK = 64 * 1024
PREVIEW = 16
KINDS = {"file": "文件", "backup": "备份", "chip": "芯片"}


@dataclass(frozen=True)
class Source:
    kind: str  # file, backup or chip
    name: str
    segments: tuple[Segment, ...]  # Sorted, not overlapping.
    sha256: str | None = None  # Of the source file; a chip, or a backup kept as several BIN files, has none.
    details: dict = field(default_factory=dict)

    @property
    def size(self) -> int:
        return sum(len(segment.data) for segment in self.segments)

    def describe(self) -> dict:
        segments = [{"address": s.address, "length": len(s.data)} for s in self.segments]
        if self.sha256 is None:  # No one file identifies the bytes, so each segment carries its hash.
            for entry, segment in zip(segments, self.segments):
                entry["sha256"] = hashlib.sha256(segment.data).hexdigest()
        return {
            "kind": self.kind,
            "name": self.name,
            **self.details,
            "sha256": self.sha256,
            "size": self.size,
            "segments": segments,
        }


def file_source(path: str, base_address: int | None = None) -> Source:
    image = load_image(path, base_address)
    details = {"path": image.path, "format": image.format}
    if image.base_address is not None:
        details["base_address"] = image.base_address
    return Source("file", image.name, image.segments, image.sha256, details)


def backup_source(path: str) -> Source:
    backup = load_backup(path)
    return Source(
        "backup",
        backup.name,
        backup.segments,
        backup.sha256,
        {
            "path": backup.metadata_path,
            "format": backup.data_format,
            "metadata_sha256": backup.metadata_sha256,
            "created": backup.metadata["created"],
            "target": backup.metadata["target"],
            "note": backup.metadata["note"],
        },
    )


def chip_source(read_result: dict, session: dict) -> Source:
    """A ``read_ranges`` result. ``session`` carries ``target``, ``probe`` and ``read_at`` from the caller."""
    segments = []
    for item in read_result.get("ranges", []):
        data = base64.b64decode(item["data"], validate=True)
        if len(data) != item["length"] or hashlib.sha256(data).hexdigest() != item["sha256"]:
            raise ToolError(f"0x{item['address']:08X} 的读取结果与其长度或 SHA256 不符")
        segments.append(Segment(item["address"], data))
    if not segments:
        raise ToolError("读取结果为空")
    target = session.get("target") or {}
    return Source(
        "chip",
        str(target.get("name") or target.get("id") or "芯片"),
        tuple(sorted(segments, key=lambda s: s.address)),
        None,
        {
            "target": target,
            "probe": session.get("probe") or {},
            "read_at": session.get("read_at", ""),
            "state_before": read_result.get("state_before", ""),
            "halted": bool(read_result.get("halted", False)),
        },
    )


def _intersect(left: tuple[Segment, ...], right: tuple[Segment, ...]):
    """(start, end, left segment, right segment) for every stretch both sides cover."""
    i = j = 0
    while i < len(left) and j < len(right):
        a, b = left[i], right[j]
        start, end = max(a.address, b.address), min(a.end, b.end)
        if start < end:
            yield start, end, a, b
        if a.end <= b.end:
            i += 1
        else:
            j += 1


def _merge(spans: list[tuple[int, int]]) -> list[tuple[int, int]]:
    merged: list[list[int]] = []
    for start, end in sorted(spans):
        if merged and merged[-1][1] >= start:
            merged[-1][1] = max(merged[-1][1], end)
        else:
            merged.append([start, end])
    return [(start, end) for start, end in merged]


def _subtract(spans: list[tuple[int, int]], minus: list[tuple[int, int]]) -> list[tuple[int, int]]:
    result = []
    minus = _merge(minus)
    for start, end in _merge(spans):
        position = start
        for cut_start, cut_end in minus:
            if cut_end <= position or cut_start >= end:
                continue
            if cut_start > position:
                result.append((position, cut_start))
            position = max(position, cut_end)
        if position < end:
            result.append((position, end))
    return result


def _ranges(spans: list[tuple[int, int]]) -> list[dict]:
    return [{"address": start, "length": end - start} for start, end in spans]


class Comparison:
    """The differences between two sources, kept compactly so millions of runs page cheaply."""

    def __init__(self, left: Source, right: Source, merge_gap: int = 0, now: datetime | None = None):
        if not 0 <= merge_gap <= MAX_MERGE_GAP:
            raise ToolError(f"合并间隔须在 0 到 {MAX_MERGE_GAP} 字节之间")
        self.left, self.right, self.merge_gap = left, right, merge_gap
        self.compared_at = (now or datetime.now().astimezone()).isoformat(timespec="seconds")
        self._starts, self._lengths, self._counts = array("I"), array("I"), array("I")
        self.diff_bytes = 0
        self.truncated = False
        overlap = []
        pattern = re.compile(rb"[^\x00](?:\x00{0,%d}[^\x00])*" % merge_gap)
        # End of the last run while the next stretch may continue it: stretches that touch (two read
        # ranges side by side, say) are one stretch of coverage, and a run may cross between them.
        self._open_end: int | None = None
        for start, end, a, b in _intersect(left.segments, right.segments):
            if not overlap or overlap[-1][1] != start:
                self._open_end = None
            overlap.append((start, end))
            self._compare(start, end, a, b, pattern)
        self.overlap = _merge(overlap)
        left_spans = [(s.address, s.end) for s in left.segments]
        right_spans = [(s.address, s.end) for s in right.segments]
        self.only_left = _subtract(left_spans, right_spans)
        self.only_right = _subtract(right_spans, left_spans)

    def _compare(self, start: int, end: int, a: Segment, b: Segment, pattern: re.Pattern) -> None:
        open_end = self._open_end
        for block in range(start, end, BLOCK):
            stop = min(end, block + BLOCK)
            x = a.data[block - a.address : stop - a.address]
            y = b.data[block - b.address : stop - b.address]
            if x == y:
                continue
            xor = (int.from_bytes(x, "little") ^ int.from_bytes(y, "little")).to_bytes(len(x), "little")
            self.diff_bytes += len(xor) - xor.count(0)
            for match in pattern.finditer(xor):
                first, last = block + match.start(), block + match.end()
                count = (last - first) - match.group().count(0)
                if open_end is not None and first - open_end <= self.merge_gap and self._lengths:
                    # Continues the run that ended in the previous block.
                    index = len(self._lengths) - 1
                    self._lengths[index] = last - self._starts[index]
                    self._counts[index] += count
                elif len(self._starts) < RUN_LIMIT:
                    self._starts.append(first)
                    self._lengths.append(last - first)
                    self._counts.append(count)
                else:
                    self.truncated = True
                    open_end = None
                    continue
                open_end = last
        self._open_end = open_end

    # paging

    @property
    def run_count(self) -> int:
        return len(self._starts)

    @property
    def equal(self) -> bool:
        return self.diff_bytes == 0 and not self.only_left and not self.only_right

    def runs(self, offset: int = 0, limit: int = 100) -> list[dict]:
        if not 1 <= limit <= PAGE_LIMIT:
            raise ToolError(f"每页 1 到 {PAGE_LIMIT} 个差异区")
        stop = min(self.run_count, max(0, offset) + limit)
        return [
            {
                "index": index,
                "address": self._starts[index],
                "length": self._lengths[index],
                "diff_bytes": self._counts[index],
            }
            for index in range(max(0, offset), stop)
        ]

    def locate(self, address: int) -> int:
        """Index of the first run that ends after ``address``; ``run_count`` when there is none."""
        index = bisect_right(self._starts, address) - 1
        if index >= 0 and self._starts[index] + self._lengths[index] > address:
            return index
        return index + 1

    @staticmethod
    def _bytes(source: Source, address: int, length: int) -> list[int | None]:
        values: list[int | None] = [None] * length
        for segment in source.segments:
            start, end = max(address, segment.address), min(address + length, segment.end)
            if start < end:
                values[start - address : end - address] = segment.data[
                    start - segment.address : end - segment.address
                ]
        return values

    def window(self, address: int, length: int) -> dict:
        if not 1 <= length <= WINDOW_LIMIT or address < 0 or address + length > 1 << 32:
            raise ToolError(f"对照窗口须在 32 位地址内，长度 1 到 {WINDOW_LIMIT} 字节")
        return {
            "address": address,
            "left": self._bytes(self.left, address, length),
            "right": self._bytes(self.right, address, length),
        }

    def summary(self) -> dict:
        return {
            "left": self.left.describe(),
            "right": self.right.describe(),
            "compared_at": self.compared_at,
            "merge_gap": self.merge_gap,
            "overlap": _ranges(self.overlap),
            "overlap_bytes": sum(end - start for start, end in self.overlap),
            "only_left": _ranges(self.only_left),
            "only_left_bytes": sum(end - start for start, end in self.only_left),
            "only_right": _ranges(self.only_right),
            "only_right_bytes": sum(end - start for start, end in self.only_right),
            "diff_bytes": self.diff_bytes,
            "run_count": self.run_count,
            "runs_truncated": self.truncated,
            "first_difference": self._starts[0] if self.run_count else None,
            "equal": self.equal,
        }

    # report

    def result_text(self) -> str:
        if self.equal:
            return "两侧完全一致"
        if not self.diff_bytes:
            return "比对范围内一致，但两侧覆盖的地址不同"
        text = f"不同 {self.diff_bytes:,} 字节，{self.run_count:,} 个差异区（合并间隔 {self.merge_gap} 字节）"
        if self.truncated:
            text += f"；差异区超过 {RUN_LIMIT:,} 个，只记录了前 {RUN_LIMIT:,} 个"
        return text

    @staticmethod
    def _side(source: Source) -> list[str]:
        info = source.describe()
        if source.kind == "file":
            where = (
                f"BIN 基地址 0x{info['base_address']:08X}"
                if info.get("base_address") is not None
                else info.get("format", "").upper()
            )
            return [KINDS["file"], source.name, where, f"SHA256 {source.sha256}", info.get("path", "")]
        if source.kind == "backup":
            data = (
                f"数据 SHA256 {source.sha256}"
                if source.sha256
                else f"数据为 {len(source.segments)} 个 BIN 文件，描述 SHA256 {info.get('metadata_sha256', '')}"
            )
            return [
                KINDS["backup"],
                source.name,
                f"创建于 {info.get('created', '')}",
                data,
                info.get("path", ""),
            ]
        probe = info.get("probe") or {}
        if info.get("halted"):
            state = "读取期间暂停了 CPU"
        elif str(info.get("state_before", "")).upper() == "RUNNING":
            state = "目标运行中读取"
        else:
            state = f"读取前目标状态 {info.get('state_before') or '未知'}"
        return [
            KINDS["chip"],
            source.name,
            f"{probe.get('probe_type', '')} {probe.get('probe_id', '')}".strip(),
            f"读取于 {info.get('read_at', '')}",
            state,
        ]

    def write_report(self, path: str | Path) -> None:
        def spans(label: str, items: list[tuple[int, int]]) -> list[str]:
            if not items:
                return [f"# {label}\t无"]
            return [f"# {label}\t0x{start:08X}–0x{end - 1:08X}\t{end - start:,} 字节" for start, end in items]

        def preview(source: Source, address: int, length: int) -> str:
            values = self._bytes(source, address, min(length, PREVIEW))
            return " ".join("--" if value is None else f"{value:02X}" for value in values)

        lines = [
            "# 内存比对报告",
            f"# 生成时间\t{self.compared_at}",
            "# A\t" + "\t".join(self._side(self.left)),
            "# B\t" + "\t".join(self._side(self.right)),
            *spans("比对范围", self.overlap),
            *spans("仅 A", self.only_left),
            *spans("仅 B", self.only_right),
            f"# 结果\t{self.result_text()}",
            "序号\t起始地址\t结束地址\t长度\t不同字节\tA 前 16 字节\tB 前 16 字节",
        ]
        for index in range(self.run_count):
            start, length = self._starts[index], self._lengths[index]
            lines.append(
                f"{index + 1}\t0x{start:08X}\t0x{start + length - 1:08X}\t{length}\t{self._counts[index]}\t"
                f"{preview(self.left, start, length)}\t{preview(self.right, start, length)}"
            )
        try:
            Path(path).write_text("\n".join(lines) + "\n", encoding="utf-8", newline="\n")
        except OSError as exc:
            raise ToolError(f"无法写入比对报告：{exc}") from exc


def compare(left: Source, right: Source, merge_gap: int = 0, now: datetime | None = None) -> Comparison:
    return Comparison(left, right, merge_gap, now)
