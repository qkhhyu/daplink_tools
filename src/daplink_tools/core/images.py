from __future__ import annotations

import hashlib
import io
from dataclasses import dataclass
from pathlib import Path

from .hexfile import parse_hex
from .models import MAX_TRANSFER, Segment, ToolError, address_range, number

MAX_IMAGES = 16
MAX_OVERLAPS = 32  # Reported in error details; the count in the message stays exact.
FORMATS = {".hex": "hex", ".bin": "bin", ".elf": "elf", ".axf": "elf", ".out": "elf"}


@dataclass(frozen=True)
class FirmwareImage:
    name: str
    sha256: str
    segments: tuple[Segment, ...]
    path: str = ""
    format: str = ""
    base_address: int | None = None  # BIN only; other formats carry their own addresses.

    @property
    def size(self) -> int:
        return sum(len(segment.data) for segment in self.segments)

    def summary(self) -> dict:
        summary = {
            "name": self.name,
            "path": self.path,
            "format": self.format,
            "sha256": self.sha256,
            "size": self.size,
            "segments": [{"address": s.address, "length": len(s.data)} for s in self.segments],
        }
        if self.base_address is not None:
            summary["base_address"] = self.base_address
        return summary


@dataclass(frozen=True)
class ImageSet:
    """Images programmed together. Segments of all images in address order; owners[i] is the
    index in ``images`` of segments[i]."""

    images: tuple[FirmwareImage, ...]
    segments: tuple[Segment, ...]
    owners: tuple[int, ...]
    overlaps: tuple[dict, ...] = ()

    @property
    def size(self) -> int:
        return sum(image.size for image in self.images)

    @property
    def name(self) -> str:
        first = self.images[0].name
        return first if len(self.images) == 1 else f"{first} 等 {len(self.images)} 个镜像"

    def summary(self) -> dict:
        single = len(self.images) == 1
        return {
            "name": self.name,
            # With several files there is no single source file, so no single hash.
            "sha256": self.images[0].sha256 if single else None,
            "size": self.size,
            "images": [image.summary() for image in self.images],
            "segments": [
                {"address": s.address, "length": len(s.data), "image": owner}
                for s, owner in zip(self.segments, self.owners)
            ],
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


def read_limited(file: Path, limit: int = 64 * 1024 * 1024) -> bytes:
    if not file.is_file():
        raise ToolError(f"找不到文件：{file}")
    if file.stat().st_size > limit:
        raise ToolError(f"文件不能超过 {limit // (1024 * 1024)} MiB")
    with file.open("rb") as stream:
        raw = stream.read(limit + 1)
    if len(raw) > limit:
        raise ToolError(f"文件不能超过 {limit // (1024 * 1024)} MiB")
    return raw


def load_image(path: str, base_address: int | None = None) -> FirmwareImage:
    """Read a file once; planning, programming and verification share immutable bytes."""
    file = Path(path)
    raw = read_limited(file)
    suffix = file.suffix.lower()
    try:
        if suffix == ".bin":
            if base_address is None:
                raise ToolError("BIN 文件必须填写写入基地址")
            segments = [Segment(base_address, raw)]
        elif suffix == ".hex":
            try:
                segments = parse_hex(raw.decode("utf-8-sig"))
            except ToolError as exc:
                raise ToolError(f"解析 {file.name} 失败：{exc}") from exc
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
        return FirmwareImage(
            file.name,
            hashlib.sha256(raw).hexdigest(),
            validated_segments(segments),
            str(path),
            FORMATS[suffix],
            base_address if suffix == ".bin" else None,
        )
    except ToolError:
        raise
    except Exception as exc:
        raise ToolError(f"解析 {file.name} 失败：{exc}") from exc


def image_specs(params: dict) -> list[dict]:
    """The files of a request: the original single ``path``, or ``images`` (docs/storage-api.md)."""
    images = params.get("images")
    if images is None:
        return [{"path": params.get("path", ""), "base_address": params.get("base_address")}]
    if params.get("path") or params.get("base_address") is not None:
        raise ToolError("请求中 images 与 path / base_address 只能二选一")
    if not isinstance(images, list) or not 1 <= len(images) <= MAX_IMAGES:
        raise ToolError(f"一次可以烧录 1 到 {MAX_IMAGES} 个镜像")
    for spec in images:
        if not isinstance(spec, dict) or not isinstance(spec.get("path"), str) or not spec["path"]:
            raise ToolError("镜像列表的每一项都需要文件路径")
    return images


def overlap_ranges(layouts: list[list[tuple[int, int]]], data: list[list[bytes]] | None = None) -> list[dict]:
    """Address ranges claimed by two images. ``layouts[i]`` lists (address, length) of image i;
    with ``data`` (the bytes of each segment) every overlap also says whether both carry the same bytes."""
    spans = sorted(
        (address, address + length, image, index)
        for image, segments in enumerate(layouts)
        for index, (address, length) in enumerate(segments)
    )
    found, active = [], []
    for start, end, image, index in spans:
        active = [span for span in active if span[1] > start]
        for other_start, other_end, other_image, other_index in active:
            if other_image == image:
                continue
            first, last = max(start, other_start), min(end, other_end)
            overlap = {"address": first, "length": last - first, "images": sorted((image, other_image))}
            if data is not None:
                mine = data[image][index][first - start : last - start]
                theirs = data[other_image][other_index][first - other_start : last - other_start]
                overlap["identical"] = mine == theirs
            found.append(overlap)
        active.append((start, end, image, index))
    return sorted(found, key=lambda overlap: (overlap["address"], overlap["images"]))


def overlap_message(names: list[str], overlaps: list[dict]) -> str:
    first = overlaps[0]
    a, b = (names[i] for i in first["images"])
    end = first["address"] + first["length"] - 1
    text = f"镜像 {a} 与 {b} 在 0x{first['address']:08X}–0x{end:08X} 重叠（{first['length']:,} 字节）"
    if first.get("identical"):
        text += "，内容相同，可能重复选择了包含同一数据的文件"
    if len(overlaps) > 1:
        text += f"；共 {len(overlaps)} 处重叠"
    return text


def load_images(specs: list[dict], strict: bool = True) -> ImageSet:
    """Load every file once. ``strict`` refuses any overlap between images (IMAGE_OVERLAP); without it the
    overlaps are only reported, for previews."""
    images = []
    for spec in specs:
        base = spec.get("base_address")
        images.append(
            load_image(spec.get("path", ""), number(base, "BIN 基地址") if base is not None else None)
        )
    overlaps = overlap_ranges(
        [[(s.address, len(s.data)) for s in image.segments] for image in images],
        [[s.data for s in image.segments] for image in images],
    )
    if overlaps and strict:
        raise ToolError(
            overlap_message([image.name for image in images], overlaps),
            code="IMAGE_OVERLAP",
            details={"overlaps": overlaps[:MAX_OVERLAPS]},
        )
    if sum(image.size for image in images) > MAX_TRANSFER:
        raise ToolError("各镜像的可加载数据合计超过 16 MiB")
    pairs = sorted(
        ((segment, owner) for owner, image in enumerate(images) for segment in image.segments),
        key=lambda pair: (pair[0].address, pair[1]),
    )
    return ImageSet(
        tuple(images),
        tuple(segment for segment, _ in pairs),
        tuple(owner for _, owner in pairs),
        tuple(overlaps),
    )


def inspect_images(specs: list[dict]) -> dict:
    image_set = load_images(specs, strict=False)
    return {**image_set.summary(), "overlaps": list(image_set.overlaps)}
