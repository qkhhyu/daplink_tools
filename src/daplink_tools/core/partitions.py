"""Flash partitions of an nRF Connect SDK build, to show which partitions an image writes.

The Partition Manager writes ``partitions.yml`` into the build folder, and ``partitions_<domain>.yml``
for the other cores. Only leaf partitions are kept: one with ``span`` groups others. Partitions in RAM
or in external flash are left out: external flash addresses are not in the CPU's address space, and
nothing is programmed into RAM.

An image copied away from its build has no table beside it. Its MCUboot images still tell the
application from the bootloader in front of it (``image_partitions``).
"""

from __future__ import annotations

import struct
from collections.abc import Sequence
from pathlib import Path

import yaml

from .models import Segment

PARTITION_FILE = "partitions.yml"
SEARCH_DEPTH = 3  # Folders above the image's own; build/<app>/zephyr/zephyr.hex needs two.
MAX_FILE_SIZE = 1024 * 1024
ROLES = ("boot", "app", "secure", "slot", "storage", "other")
ROLE_NAMES = {
    "boot": "引导程序",
    "app": "应用",
    "secure": "安全固件",
    "slot": "升级槽",
    "storage": "数据存储",
    "other": "其他",
}
_SKIPPED_REGIONS = ("external", "sram", "ram_")
_BOOT = {"mcuboot", "b0", "b0n", "s0", "s1", "s0_pad", "s1_pad", "s0_image", "s1_image", "provision"}
_STORAGE = ("storage", "settings", "nvs", "littlefs", "lfs", "fcb", "zms")
_SECURE_STORAGE = ("_its", "_ps", "nv_counters")


def partition_role(name: str) -> str:
    """What a partition holds, from its name: one of ``ROLES``."""
    name = name.lower()
    if name.startswith("mcuboot_pad") or name in {"app", "app_image"} or name.startswith("mcuboot_primary"):
        return "app"  # The pad holds the primary image's MCUboot header.
    if "secondary" in name or "scratch" in name:
        return "slot"
    if name in _BOOT:
        return "boot"
    if name.startswith(("tfm", "spm")):
        return "storage" if name.endswith(_SECURE_STORAGE) or "storage" in name else "secure"
    if any(word in name for word in _STORAGE):
        return "storage"
    return "other"


def find_partition_file(image: str | Path) -> Path | None:
    """``partitions.yml`` in the image's folder or up to ``SEARCH_DEPTH`` folders above it."""
    folder = Path(image).resolve().parent
    for _ in range(SEARCH_DEPTH + 1):
        candidate = folder / PARTITION_FILE
        if candidate.is_file():
            return candidate
        if folder.parent == folder:
            break
        folder = folder.parent
    return None


def _read(path: Path) -> dict:
    if path.stat().st_size > MAX_FILE_SIZE:
        raise ValueError(f"{path.name} 超过 1 MiB")
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError(f"{path.name} 不是分区表")
    return data


def load_partitions(path: str | Path) -> list[dict]:
    """Leaf partitions of ``path`` and of the other domains' files beside it, in address order:
    ``{"name", "address", "size", "region", "role"}``. Raises ``ValueError`` or ``OSError``."""
    path = Path(path)
    files = [path, *sorted(path.parent.glob("partitions_*.yml"))]
    seen: set[tuple] = set()
    result = []
    for index, file in enumerate(files):
        try:
            data = _read(file)
        except (OSError, ValueError, yaml.YAMLError):
            if index == 0:
                raise
            continue  # Another domain's file does not hide this one.
        for name, entry in data.items():
            if not isinstance(entry, dict) or "span" in entry:
                continue
            address, size = entry.get("address"), entry.get("size")
            region = str(entry.get("region") or "")
            if not isinstance(address, int) or not isinstance(size, int) or size <= 0 or address < 0:
                continue
            if any(word in region.lower() for word in _SKIPPED_REGIONS):
                continue
            if str(name).lower().startswith("empty"):
                continue  # Free space the Partition Manager filled in.
            key = (str(name), address, size)
            if key in seen:
                continue
            seen.add(key)
            result.append(
                {
                    "name": str(name),
                    "address": address,
                    "size": size,
                    "region": region,
                    "role": partition_role(str(name)),
                }
            )
    return sorted(result, key=lambda item: (item["address"], -item["size"]))


def covered_bytes(segments: list[dict], partitions: list[dict]) -> int:
    """How many bytes of ``segments`` (``{"address", "length"}``) lie inside a partition."""
    total = 0
    for segment in segments:
        start, end = segment["address"], segment["address"] + segment["length"]
        for partition in partitions:
            low = max(start, partition["address"])
            high = min(end, partition["address"] + partition["size"])
            if high > low:
                total += high - low
    return total


def partitions_for(paths: list[str], segments: list[dict], data: Sequence[Segment] = ()) -> dict:
    """The partitions of an image: ``{"partitions", "partition_file"}`` when a ``partitions.yml`` near
    one of ``paths`` places some of ``segments``. Otherwise ``data``, the image's own segments, may tell
    them by its MCUboot images: ``{"partitions", "partitions_inferred": True}``. ``"partition_error"``
    says that a table was found but cannot be read; ``"partition_mismatch"``, that one was found but
    belongs to another firmware: no partition starts where the image's MCUboot images do."""
    images = mcuboot_images(data)
    result: dict = {}
    for image in paths:
        file = find_partition_file(image) if image else None
        if file is None:
            continue
        try:
            partitions = load_partitions(file)
        except (OSError, ValueError, yaml.YAMLError) as exc:
            result["partition_error"] = f"{file}：{exc}"
            break
        if not partitions or not covered_bytes(segments, partitions):
            continue
        if images and not any(_fits(item, partitions) for item in images):
            # One folder often collects the firmware of several products, and one table beside them.
            first = images[0]
            result["partition_mismatch"] = (
                f"{file} 不是这个固件的分区表：镜像里的 MCUboot 镜像"
                f"（0x{first['address']:08X}–0x{first['address'] + first['size'] - 1:08X}）不在它的一个槽内"
            )
            continue
        return {"partitions": partitions, "partition_file": str(file)}
    inferred = _inferred(data, images)
    if inferred:
        result.update(partitions=inferred, partitions_inferred=True)
    return result


# An MCUboot image, as imgtool signs it: a header, the code, then the TLV area with the hash and the
# signature (docs.mcuboot.com/design.html#image-format).
MCUBOOT_MAGIC = 0x96F3B83D
MAX_HEADER = 0x10000
_HEADER = struct.Struct("<IIHHII")  # magic, load address, header size, protected TLV size, image size, flags
_VERSION = struct.Struct("<BBHI")  # major, minor, revision, build number, at offset 20 of the header
_TLV_INFO = struct.Struct("<HH")  # magic, size of the area including this info
_TLV_MAGIC, _PROTECTED_TLV_MAGIC = 0x6907, 0x6908
_SLOT_ALIGN = 0x100  # A slot starts on an erase sector, and none is smaller.


def _bytes_at(segments: Sequence[Segment], address: int, length: int) -> bytes | None:
    """``length`` bytes from ``address`` on, when ``segments`` (in address order) hold every one."""
    found, cursor, end = bytearray(), address, address + length
    for segment in segments:
        if segment.end <= cursor:
            continue
        if segment.address > cursor:
            return None
        piece = segment.data[cursor - segment.address : end - segment.address]
        found += piece
        cursor += len(piece)
        if cursor >= end:
            return bytes(found)
    return None


def _mcuboot_image(segments: Sequence[Segment], address: int) -> dict | None:
    header = _bytes_at(segments, address, 32)
    if header is None:
        return None
    magic, _load, header_size, protected_size, image_size, _flags = _HEADER.unpack_from(header)
    if magic != MCUBOOT_MAGIC or not 32 <= header_size <= MAX_HEADER or not image_size:
        return None
    tlv = address + header_size + image_size
    if protected_size:
        info = _bytes_at(segments, tlv, 4)
        if info is None or _TLV_INFO.unpack(info) != (_PROTECTED_TLV_MAGIC, protected_size):
            return None
        tlv += protected_size
    info = _bytes_at(segments, tlv, 4)
    if info is None:
        return None
    magic, size = _TLV_INFO.unpack(info)
    if magic != _TLV_MAGIC or size < 4 or _bytes_at(segments, tlv + size - 1, 1) is None:
        return None
    major, minor, revision, build = _VERSION.unpack_from(header, 20)
    return {
        "address": address,
        "size": tlv + size - address,
        "header_size": header_size,
        "version": f"{major}.{minor}.{revision}+{build}",
    }


def mcuboot_images(segments: Sequence[Segment]) -> list[dict]:
    """The MCUboot images in an image's data, in address order: ``{"address", "size", "header_size",
    "version"}``. A header counts only where its TLV area follows the code, so the magic number in code
    that checks images is not taken for one."""
    segments = sorted(segments, key=lambda segment: segment.address)
    magic = MCUBOOT_MAGIC.to_bytes(4, "little")
    found: list[dict] = []
    for segment in segments:
        position = segment.data.find(magic)
        while position >= 0:
            address = segment.address + position
            image = None
            if (position == 0 or address % _SLOT_ALIGN == 0) and not any(
                item["address"] <= address < item["address"] + item["size"] for item in found
            ):
                image = _mcuboot_image(segments, address)
            if image is not None:
                found.append(image)
                position = address + image["size"] - segment.address  # Past the image's own code.
            else:
                position += 1
            position = segment.data.find(magic, position)
    return sorted(found, key=lambda item: item["address"])


def _fits(image: dict, partitions: list[dict]) -> bool:
    """Whether an MCUboot image sits in one slot of a table: a partition starts where the image does,
    and the ones under it make up the primary slot (header, TF-M, application) or the update slot."""
    end = image["address"] + image["size"]
    under = [p for p in partitions if p["address"] < end and p["address"] + p["size"] > image["address"]]
    roles = {p["role"] for p in under}
    starts = any(p["address"] == image["address"] for p in under)
    return starts and (roles <= {"app", "secure"} or roles == {"slot"})


def image_partitions(segments: Sequence[Segment]) -> list[dict]:
    """Partitions told by the image itself, for when no ``partitions.yml`` is found: each MCUboot image
    is an application, and the data in front of the first one is the bootloader, up to that image."""
    return _inferred(segments, mcuboot_images(segments))


def _inferred(segments: Sequence[Segment], images: list[dict]) -> list[dict]:
    if not images:
        return []
    first = images[0]["address"]
    result = []
    below = [segment.address for segment in segments if segment.address < first]
    if below:
        start = min(below)
        result.append(
            {
                "name": ROLE_NAMES["boot"],
                "address": start,
                "size": first - start,
                "region": "",
                "role": "boot",
                "note": "第一个 MCUboot 镜像之前的数据",
            }
        )
    for index, image in enumerate(images, 1):
        result.append(
            {
                "name": "应用镜像" if len(images) == 1 else f"应用镜像 {index}",
                "address": image["address"],
                "size": image["size"],
                "region": "",
                "role": "app",
                "note": f"MCUboot 镜像，版本 {image['version']}，镜像头 {image['header_size']:#x} 字节",
            }
        )
    return result
