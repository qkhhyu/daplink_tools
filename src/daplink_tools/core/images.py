from __future__ import annotations

import hashlib
import io
from dataclasses import dataclass
from pathlib import Path

from .models import MAX_TRANSFER, Segment, ToolError, address_range


@dataclass(frozen=True)
class FirmwareImage:
    name: str
    sha256: str
    segments: tuple[Segment, ...]

    @property
    def size(self) -> int:
        return sum(len(segment.data) for segment in self.segments)

    def summary(self) -> dict:
        return {
            "name": self.name,
            "sha256": self.sha256,
            "size": self.size,
            "segments": [{"address": s.address, "length": len(s.data)} for s in self.segments],
        }


def validated_segments(segments: list[Segment]) -> tuple[Segment, ...]:
    segments = sorted((s for s in segments if s.data), key=lambda s: s.address)
    if not segments or sum(len(s.data) for s in segments) > MAX_TRANSFER:
        raise ToolError("镜像为空或可加载数据超过 16 MiB")
    for index, segment in enumerate(segments):
        address_range(segment.address, len(segment.data))
        if index and segments[index - 1].end > segment.address:
            raise ToolError(f"镜像地址段在 0x{segment.address:08X} 重叠")
    return tuple(segments)


def load_image(path: str, base_address: int | None = None) -> FirmwareImage:
    """Read a file once; planning, programming and verification share immutable bytes."""
    file = Path(path)
    if not file.is_file():
        raise ToolError(f"找不到文件：{file}")
    if file.stat().st_size > 64 * 1024 * 1024:
        raise ToolError("文件不能超过 64 MiB")
    with file.open("rb") as stream:
        raw = stream.read(64 * 1024 * 1024 + 1)
    if len(raw) > 64 * 1024 * 1024:
        raise ToolError("文件不能超过 64 MiB")
    suffix = file.suffix.lower()
    try:
        if suffix == ".bin":
            if base_address is None:
                raise ToolError("BIN 文件必须填写写入基地址")
            segments = [Segment(base_address, raw)]
        elif suffix == ".hex":
            from intelhex import IntelHex

            ih = IntelHex(io.StringIO(raw.decode("utf-8-sig")))
            if sum(end - start for start, end in ih.segments()) > MAX_TRANSFER:
                raise ToolError("HEX 可加载数据超过 16 MiB")
            segments = [
                Segment(start, ih.tobinstr(start=start, size=end - start)) for start, end in ih.segments()
            ]
        elif suffix in {".elf", ".axf", ".out"}:
            from elftools.elf.elffile import ELFFile

            elf = ELFFile(io.BytesIO(raw))
            if elf.elfclass != 32 or not elf.little_endian:
                raise ToolError("首版仅支持 32 位小端 ELF")
            segments = [
                Segment(int(segment["p_paddr"]), segment.data())
                for segment in elf.iter_segments()
                if segment["p_type"] == "PT_LOAD" and segment["p_filesz"] > 0
            ]
        else:
            raise ToolError("支持的固件格式为 HEX / BIN / ELF / AXF / OUT")
        return FirmwareImage(file.name, hashlib.sha256(raw).hexdigest(), validated_segments(segments))
    except ToolError:
        raise
    except Exception as exc:
        raise ToolError(f"解析 {file.name} 失败：{exc}") from exc
