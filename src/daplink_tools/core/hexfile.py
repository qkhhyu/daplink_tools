"""Intel HEX reading and writing without a dictionary entry per byte.

Reading accepts the records toolchains write: 00 data, 01 end of file, 02 and 04 address bases, and
03 and 05 start addresses, which carry no data and are skipped. Every checksum is checked. Writing
produces the layout docs/storage-api.md fixes for backups: 00, 04 and 01 records, 16 data bytes a
record aligned to 16-byte addresses, CRLF line ends.
"""

from __future__ import annotations

from .models import Segment, ToolError

RECORD_BYTES = 16


def _record(kind: int, offset: int, data: bytes) -> str:
    body = bytes([len(data), offset >> 8, offset & 0xFF, kind]) + data
    return ":" + (body + bytes([-sum(body) & 0xFF])).hex().upper()


def parse_hex(text: str) -> list[Segment]:
    """Contiguous runs of data in address order. Data given twice for one address is an error."""
    records: list[tuple[int, bytes]] = []
    base = 0
    for line_number, line in enumerate(text.splitlines(), 1):
        line = line.strip()
        if not line:
            continue
        if not line.startswith(":"):
            raise ToolError(f"第 {line_number} 行不是 HEX 记录")
        try:
            raw = bytes.fromhex(line[1:])
        except ValueError:
            raise ToolError(f"第 {line_number} 行含有非十六进制字符") from None
        if len(raw) < 5 or len(raw) != raw[0] + 5:
            raise ToolError(f"第 {line_number} 行的长度与记录声明的不符")
        if sum(raw) & 0xFF:
            raise ToolError(f"第 {line_number} 行校验和错误")
        kind, offset, data = raw[3], int.from_bytes(raw[1:3], "big"), raw[4:-1]
        if kind == 0:
            if data:
                records.append((base + offset, data))
        elif kind == 1:
            break
        elif kind in (2, 4):
            if len(data) != 2:
                raise ToolError(f"第 {line_number} 行的地址记录长度错误")
            base = int.from_bytes(data, "big") << (4 if kind == 2 else 16)
        elif kind not in (3, 5):
            raise ToolError(f"第 {line_number} 行的记录类型 {kind:02X} 不受支持")
    records.sort(key=lambda record: record[0])
    segments: list[tuple[int, bytearray]] = []
    for address, data in records:
        if segments:
            start, buffer = segments[-1]
            end = start + len(buffer)
            if address < end:
                raise ToolError(f"HEX 数据在 0x{address:08X} 重复出现")
            if address == end:
                buffer.extend(data)
                continue
        segments.append((address, bytearray(data)))
    return [Segment(address, bytes(buffer)) for address, buffer in segments]


def format_hex(segments: list[Segment] | tuple[Segment, ...]) -> bytes:
    """Every byte of every segment; segments must be sorted and must not overlap."""
    lines: list[str] = []
    upper = None
    previous_end = 0
    for segment in segments:
        if segment.address < previous_end:
            raise ToolError(f"HEX 写出的地址段在 0x{segment.address:08X} 重叠或未排序")
        if segment.end > 1 << 32:
            raise ToolError("地址范围超过 32 位地址空间")
        previous_end = segment.end
        position = segment.address
        while position < segment.end:
            # Aligned records never cross a 64 KiB boundary, so one 04 record covers each of them.
            size = min(RECORD_BYTES - position % RECORD_BYTES, segment.end - position)
            if position >> 16 != upper:
                upper = position >> 16
                lines.append(_record(4, 0, upper.to_bytes(2, "big")))
            start = position - segment.address
            lines.append(_record(0, position & 0xFFFF, segment.data[start : start + size]))
            position += size
    lines.append(_record(1, 0, b""))
    return ("\r\n".join(lines) + "\r\n").encode("ascii")
