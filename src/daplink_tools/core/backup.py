"""Backup files, as docs/storage-api.md fixes them: the bytes as Intel HEX or raw BIN, and a JSON description.

Writing and checking live here, without Qt or hardware access, so the window (which writes backups
in a background thread), the comparison and the worker's restore all use one implementation.
"""

from __future__ import annotations

import contextlib
import glob
import hashlib
import json
import os
import re
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from daplink_tools import __version__

from .hexfile import format_hex, parse_hex
from .images import read_limited
from .models import MAX_TRANSFER, Segment, ToolError, number

FORMAT = "memory-backup"
VERSION = 1
DATA_FORMAT = "ihex"  # The default.
DATA_FORMATS = ("ihex", "bin")
SUFFIX = ".backup.json"
MAX_RANGES = 256
MAX_METADATA = 1024 * 1024
INVALID = "BACKUP_INVALID"
MODIFIED = "BACKUP_MODIFIED"
_SHA256 = re.compile(r"[0-9a-f]{64}")
_PIECE = re.compile(r"-0x[0-9A-Fa-f]{8}$")  # How a BIN file of a backup with several ranges ends.


@dataclass(frozen=True)
class BackupRange:
    index: int
    address: int
    length: int
    region: str
    config: bool
    sha256: str

    @property
    def end(self) -> int:
        return self.address + self.length

    def to_dict(self) -> dict:
        return {
            "index": self.index,
            "address": self.address,
            "length": self.length,
            "region": self.region,
            "config": self.config,
            "sha256": self.sha256,
        }


@dataclass(frozen=True)
class DataFile:
    path: str
    size: int
    sha256: str

    @property
    def name(self) -> str:
        return Path(self.path).name

    def to_dict(self) -> dict:
        return {"file": self.name, "path": self.path, "size": self.size, "sha256": self.sha256}


@dataclass(frozen=True)
class Backup:
    name: str
    metadata_path: str
    metadata: dict
    metadata_sha256: str
    data_format: str  # ihex or bin
    data_files: tuple[DataFile, ...]  # One HEX, or one BIN per range in range order.
    ranges: tuple[BackupRange, ...]
    segments: tuple[Segment, ...]  # One per range, exactly its bytes.

    @property
    def size(self) -> int:
        return sum(item.length for item in self.ranges)

    @property
    def data_path(self) -> str:
        return self.data_files[0].path

    @property
    def sha256(self) -> str | None:
        """The data file's hash; None when the bytes are split over several BIN files."""
        return self.data_files[0].sha256 if len(self.data_files) == 1 else None

    def summary(self) -> dict:
        return {
            "name": self.name,
            "path": self.metadata_path,
            "format": self.data_format,
            "data_path": self.data_path,
            "data_files": [item.to_dict() for item in self.data_files],
            "sha256": self.sha256,
            "metadata_sha256": self.metadata_sha256,
            "created": self.metadata["created"],
            "note": self.metadata["note"],
            "target": self.metadata["target"],
            "probe": self.metadata["probe"],
            "read": self.metadata["read"],
            "size": self.size,
            "ranges": [item.to_dict() for item in self.ranges],
        }


def _invalid(message: str, path: Path) -> ToolError:
    return ToolError(message, code=INVALID, details={"path": str(path)})


def _modified(message: str, path: Path, index: int | None = None) -> ToolError:
    details = {"path": str(path)}
    if index is not None:
        details["index"] = index
    return ToolError(message, code=MODIFIED, details=details)


def metadata_file(path: str | Path) -> Path:
    """The description of a backup, given it or one of its data files."""
    file = Path(path)
    if file.name.lower().endswith(SUFFIX):
        return file
    suffix = file.suffix.lower()
    if suffix in (".hex", ".bin"):
        direct = file.with_name(file.stem + SUFFIX)
        piece = _PIECE.search(file.stem) if suffix == ".bin" else None
        if piece and not direct.is_file():
            return file.with_name(file.stem[: piece.start()] + SUFFIX)
        return direct
    raise _invalid(f"{file.name} 不是备份文件；请选择 {SUFFIX}，或备份的 .hex、.bin 数据文件", file)


def backup_stem(path: str | Path) -> str:
    name = metadata_file(path).name
    return name[: -len(SUFFIX)]


def data_names(stem: str, data_format: str, starts: list[int]) -> list[str]:
    """The data files of a backup: ``<stem>.hex``; as BIN ``<stem>.bin`` for one range, else
    ``<stem>-0x<start>.bin`` for each."""
    if data_format == "ihex":
        return [stem + ".hex"]
    if len(starts) == 1:
        return [stem + ".bin"]
    return [f"{stem}-0x{start:08X}.bin" for start in starts]


def _safe(text: str) -> str:
    return re.sub(r"[^0-9A-Za-z._-]+", "_", text).strip("_") or "target"


def backup_name(target: str, ranges: list[dict], regions: list[dict], when: datetime | None = None) -> str:
    """``<target>-<regions or start addresses>-<YYYYMMDD-HHMMSS>``; whole regions use their names."""
    parts: list[str] = []
    for item in ranges:
        region = next(
            (r for r in regions if r["start"] == item["address"] and r["length"] == item["length"]), None
        )
        part = _safe(region["name"]) if region else f"0x{item['address']:08X}"
        if part not in parts:
            parts.append(part)
    middle = "+".join(parts[:3]) + (f"-{len(parts)}段" if len(parts) > 3 else "")
    return f"{_safe(target)}-{middle}-{(when or datetime.now()):%Y%m%d-%H%M%S}"


def _taken(stem: Path) -> bool:
    if any(stem.with_name(stem.name + end).exists() for end in (SUFFIX, ".hex", ".bin")):
        return True
    return any(stem.parent.glob(glob.escape(stem.name) + "-0x*.bin"))


def unique_stem(folder: str | Path, name: str) -> Path:
    """A stem in ``folder`` that no backup uses yet, in either data format: name, name-2, name-3, …"""
    folder = Path(folder)
    candidate, number_ = folder / name, 1
    while _taken(candidate):
        number_ += 1
        candidate = folder / f"{name}-{number_}"
    return candidate


def plan_ranges(ranges: list[tuple[int, int]], regions: list[dict]) -> list[dict]:
    """Requested (address, length) pairs split at region boundaries, each piece inside one Flash region.

    Returns ``{"address", "length", "region", "config"}`` in address order. Anything outside Flash,
    overlapping or over 16 MiB is refused, with the same limits ``write_backup`` checks.
    """
    pieces = []
    for address, length in sorted(ranges):
        end = address + length
        while address < end:
            region = next((r for r in regions if r["start"] <= address < r["start"] + r["length"]), None)
            if region is None or region.get("kind") != "flash":
                raise ToolError(f"0x{address:08X} 不在 Flash 区域内；备份只限 Flash，RAM 请在内存页导出 BIN")
            if not region.get("readable", True):
                raise ToolError(f"区域 {region['name']} 不可读取")
            piece_end = min(end, region["start"] + region["length"])
            pieces.append(
                {
                    "address": address,
                    "length": piece_end - address,
                    "region": region["name"],
                    "config": not region.get("erasable", False),
                }
            )
            address = piece_end
    _check_layout([(p["address"], p["length"]) for p in pieces])
    return pieces


def _check_layout(spans: list[tuple[int, int]]) -> None:
    if not 1 <= len(spans) <= MAX_RANGES:
        raise ToolError(f"备份范围须为 1 到 {MAX_RANGES} 段")
    previous_end = 0
    for address, length in spans:
        if length < 1 or address + length > 1 << 32:
            raise ToolError("备份范围的地址或长度无效")
        if address < previous_end:
            raise ToolError(f"备份范围在 0x{address:08X} 重叠")
        previous_end = address + length
    if sum(length for _, length in spans) > MAX_TRANSFER:
        raise ToolError("备份总长度不能超过 16 MiB")


def _encode_metadata(metadata: dict) -> bytes:
    return (json.dumps(metadata, ensure_ascii=False, indent=2) + "\n").encode("utf-8")


def _write_file(path: Path, data: bytes) -> None:
    with path.open("wb") as stream:
        stream.write(data)
        stream.flush()
        os.fsync(stream.fileno())


def _remove(paths: list[Path]) -> None:
    for path in paths:
        with contextlib.suppress(OSError):
            path.unlink(missing_ok=True)


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def write_backup(
    stem: str | Path,
    captured: list[dict],
    *,
    regions: list[dict],
    target: dict,
    probe: dict,
    read: dict,
    note: str = "",
    data_format: str = DATA_FORMAT,
    overwrite: bool = False,
    created: datetime | None = None,
) -> Backup:
    """Write a backup's data and ``<stem>.backup.json``, then check them by loading them again.

    ``data_format`` is ``ihex`` (one ``<stem>.hex``) or ``bin`` (the raw bytes of each range in a file of its
    own, named by ``data_names``). ``captured`` holds the ranges of one ``read_ranges`` result with ``data``
    decoded to bytes. The data files are written first and the description last, so a description only
    appears beside complete data.
    """
    if data_format not in DATA_FORMATS:
        raise ToolError(f"不支持的备份数据格式：{data_format}")
    stem = Path(stem)
    pieces = plan_ranges([(item["address"], item["length"]) for item in captured], regions)
    by_address = {item["address"]: item for item in captured}
    entries, segments = [], []
    for piece in pieces:
        item = by_address.get(piece["address"])
        if item is None or item["length"] != piece["length"]:
            raise ToolError(f"备份范围 0x{piece['address']:08X} 跨越区域边界，请按区域分段读取")
        data = item["data"]
        if len(data) != item["length"]:
            raise ToolError(f"0x{item['address']:08X} 的读取结果长度不符")
        digest = _sha256(data)
        if item.get("sha256") and item["sha256"] != digest:
            raise ToolError(f"0x{item['address']:08X} 的读取结果与其 SHA256 不符")
        entries.append(
            {
                "address": f"0x{piece['address']:08X}",
                "length": piece["length"],
                "region": piece["region"],
                "config": piece["config"],
                "sha256": digest,
            }
        )
        segments.append(Segment(piece["address"], bytes(data)))
    names = data_names(stem.name, data_format, [segment.address for segment in segments])
    contents = [format_hex(segments)] if data_format == "ihex" else [segment.data for segment in segments]
    data_paths = [stem.with_name(name) for name in names]
    meta_path = stem.with_name(stem.name + SUFFIX)
    if not overwrite:
        existing = next((path for path in (*data_paths, meta_path) if path.exists()), None)
        if existing is not None:
            raise ToolError(f"备份文件已存在：{existing.name}")
    if data_format == "ihex":
        data = {"file": names[0], "format": "ihex", "size": len(contents[0]), "sha256": _sha256(contents[0])}
    else:
        data = {
            "format": "bin",
            "files": [
                {"file": name, "size": len(content), "sha256": _sha256(content)}
                for name, content in zip(names, contents)
            ],
        }
    metadata = {
        "format": FORMAT,
        "version": VERSION,
        "created": (created or datetime.now().astimezone()).isoformat(timespec="seconds"),
        "tool": {"name": "daplink-tools", "version": __version__},
        "note": note,
        "data": data,
        "target": {"id": str(target.get("id", "")), "name": str(target.get("name", ""))},
        "probe": {key: str(probe.get(key, "")) for key in ("backend", "probe_type", "probe_id")},
        "read": {
            "state_before": str(read.get("state_before", "")),
            "halted": bool(read.get("halted", False)),
            "frequency": read.get("frequency"),
        },
        "ranges": entries,
        "total_bytes": sum(len(segment.data) for segment in segments),
    }
    files = [*zip(data_paths, contents), (meta_path, _encode_metadata(metadata))]
    partial = [path.with_name(path.name + ".part") for path, _ in files]
    placed: list[Path] = []
    try:
        stem.parent.mkdir(parents=True, exist_ok=True)
        for (_, content), part in zip(files, partial):
            _write_file(part, content)
        for (path, _), part in zip(files, partial):
            os.replace(part, path)
            placed.append(path)
    except OSError as exc:
        _remove(placed)  # Data files without their description would only confuse the list.
        raise ToolError(f"无法写入备份：{exc}") from exc
    finally:
        _remove(partial)
    try:
        backup = load_backup(meta_path)
        if backup.segments != tuple(segments):
            raise ToolError("重新读取的内容与读到的数据不同")
    except ToolError as exc:
        _remove([meta_path, *data_paths])
        raise ToolError(f"备份写出后自检失败，已删除写出的文件：{exc}") from exc
    return backup


def _metadata(path: Path) -> tuple[dict, bytes]:
    if not path.is_file():
        raise _invalid(f"找不到备份描述文件：{path.name}", path)
    try:
        raw = read_limited(path, MAX_METADATA)
        metadata = json.loads(raw.decode("utf-8-sig"))
    except (ToolError, ValueError) as exc:
        raise _invalid(f"无法读取备份描述 {path.name}：{exc}", path) from exc
    if not isinstance(metadata, dict) or metadata.get("format") != FORMAT:
        raise _invalid(f"{path.name} 不是本工具的备份描述", path)
    if metadata.get("version") != VERSION:
        raise _invalid(f"备份格式版本 {metadata.get('version')!r} 不受支持（本工具支持 {VERSION}）", path)
    return metadata, raw


def _field(container, key: str, kind: type, where: str, path: Path):
    value = container.get(key) if isinstance(container, dict) else None
    if not isinstance(value, kind) or isinstance(value, bool) and kind is not bool:
        raise _invalid(f"备份描述缺少或写错了 {where}", path)
    return value


def _ranges(metadata: dict, path: Path) -> tuple[BackupRange, ...]:
    for key in ("created", "note"):
        _field(metadata, key, str, key, path)
    for key in ("tool", "target", "probe", "read"):
        _field(metadata, key, dict, key, path)
    items = _field(metadata, "ranges", list, "ranges", path)
    ranges = []
    for index, item in enumerate(items):
        where = f"ranges[{index}]"
        try:
            address = number(item.get("address", "") if isinstance(item, dict) else "", "地址")
            length = number(_field(item, "length", int, f"{where}.length", path), "长度")
        except ToolError as exc:
            raise _invalid(f"{where}：{exc}", path) from exc
        digest = _field(item, "sha256", str, f"{where}.sha256", path)
        if not _SHA256.fullmatch(digest):
            raise _invalid(f"{where}.sha256 格式错误", path)
        ranges.append(
            BackupRange(
                index,
                address,
                length,
                _field(item, "region", str, f"{where}.region", path),
                _field(item, "config", bool, f"{where}.config", path),
                digest,
            )
        )
    try:
        _check_layout([(item.address, item.length) for item in ranges])
    except ToolError as exc:
        raise _invalid(str(exc), path) from exc
    if _field(metadata, "total_bytes", int, "total_bytes", path) != sum(item.length for item in ranges):
        raise _invalid("备份描述中的 total_bytes 与各段长度之和不符", path)
    return tuple(ranges)


def _data(metadata: dict, ranges: tuple[BackupRange, ...], path: Path) -> tuple[str, tuple[DataFile, ...]]:
    """The data format and files the description names. A BIN file holds exactly one range's bytes, so its
    size and hash must be that range's."""
    data = _field(metadata, "data", dict, "data", path)
    kind = _field(data, "format", str, "data.format", path)
    if kind == "ihex":
        entries = [("data", data)]
    elif kind == "bin":
        items = _field(data, "files", list, "data.files", path)
        if len(items) != len(ranges):
            raise _invalid("备份描述中 data.files 的数量与 ranges 不同：每段对应一个 BIN 文件", path)
        entries = [(f"data.files[{index}]", item) for index, item in enumerate(items)]
    else:
        raise _invalid(f"不支持的备份数据格式：{kind}", path)
    files = []
    for index, (where, entry) in enumerate(entries):
        name = _field(entry, "file", str, f"{where}.file", path)
        if not name or name in {".", ".."} or any(mark in name for mark in "/\\:"):
            raise _invalid("备份描述中的数据文件名不能包含目录", path)
        size = _field(entry, "size", int, f"{where}.size", path)
        digest = _field(entry, "sha256", str, f"{where}.sha256", path)
        if not _SHA256.fullmatch(digest):
            raise _invalid(f"备份描述中的 {where}.sha256 格式错误", path)
        if kind == "bin" and (size != ranges[index].length or digest != ranges[index].sha256):
            raise _invalid(f"备份描述中 {where} 的大小或 SHA256 与第 {index + 1} 段不符", path)
        files.append(DataFile(str(path.with_name(name)), size, digest))
    if len({item.name.lower() for item in files}) != len(files):
        raise _invalid("备份描述中的数据文件名重复", path)
    return kind, tuple(files)


def read_metadata(path: str | Path) -> dict:
    """A checked description without reading the data, for listing a folder. ``data_exists`` says whether
    all data files are still there; their content is only verified by ``load_backup``. ``sha256`` is the
    data file's hash, or None when the bytes are split over several BIN files."""
    meta_path = metadata_file(path)
    metadata, raw = _metadata(meta_path)
    ranges = _ranges(metadata, meta_path)
    kind, files = _data(metadata, ranges, meta_path)
    return {
        "name": backup_stem(meta_path),
        "path": str(meta_path),
        "format": kind,
        "data_path": files[0].path,
        "data_files": [item.to_dict() for item in files],
        "data_exists": all(Path(item.path).is_file() for item in files),
        "sha256": files[0].sha256 if len(files) == 1 else None,
        "metadata_sha256": _sha256(raw),
        "created": metadata["created"],
        "note": metadata["note"],
        "target": metadata["target"],
        "probe": metadata["probe"],
        "read": metadata["read"],
        "size": sum(item.length for item in ranges),
        "ranges": [item.to_dict() for item in ranges],
    }


def _file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _data_state(entry: dict) -> tuple[str, str]:
    files = entry["data_files"]
    for item in files:
        if not Path(item["path"]).is_file():
            return "missing", f"找不到备份数据文件：{item['file']}"
    for item in files:
        try:
            same = _file_sha256(Path(item["path"])) == item["sha256"]
        except OSError as exc:
            return "invalid", f"无法读取 {item['file']}：{exc}"
        if not same:
            who = f"数据文件 {item['file']} " if len(files) > 1 else "数据文件"
            return "modified", f"{who}与描述记录的 SHA256 不符，文件可能在备份后被修改"
    return "ok", ""


def list_backups(folder: str | Path) -> list[dict]:
    """The backups in ``folder``, newest first, for a list in the window.

    Each entry is ``read_metadata`` plus ``state``: ``ok`` when every data file still has the recorded
    SHA256, ``modified``, ``missing`` (a data file is gone) or ``invalid`` (then only ``name``, ``path`` and
    ``message``). Hashing the data files is quick; the full check of every range is ``load_backup``'s.
    """
    folder = Path(folder)
    if not folder.is_dir():
        return []
    entries = []
    for path in folder.glob("*" + SUFFIX):
        try:
            entry = read_metadata(path)
        except ToolError as exc:
            entries.append(
                {"name": backup_stem(path), "path": str(path), "state": "invalid", "message": str(exc)}
            )
            continue
        state, message = _data_state(entry)
        entry.update(state=state, message=message)
        entries.append(entry)
    entries.sort(key=lambda entry: entry["name"])
    entries.sort(key=_created, reverse=True)
    return entries


def _created(entry: dict) -> float:
    try:
        return datetime.fromisoformat(str(entry.get("created", ""))).timestamp()
    except ValueError:
        return float("-inf")  # Unreadable descriptions go last.


def _hex_segments(
    content: bytes, file: DataFile, ranges: tuple[BackupRange, ...], meta_path: Path
) -> list[Segment]:
    if _sha256(content) != file.sha256 or len(content) != file.size:
        raise _modified(
            f"备份 {backup_stem(meta_path)} 的数据文件与描述记录的 SHA256 不符，文件可能在备份后被修改",
            meta_path,
        )
    try:
        parsed = parse_hex(content.decode("ascii"))
    except (ToolError, UnicodeDecodeError) as exc:
        raise _modified(f"备份数据文件无法解析：{exc}", meta_path) from exc
    coverage: list[list[int]] = []
    for item in ranges:
        if coverage and coverage[-1][1] == item.address:
            coverage[-1][1] = item.end
        else:
            coverage.append([item.address, item.end])
    if [[s.address, s.end] for s in parsed] != coverage:
        raise _modified("备份数据文件覆盖的地址与描述中的范围不一致", meta_path)
    segments = []
    for item in ranges:
        source = next(s for s in parsed if s.address <= item.address and item.end <= s.end)
        data = source.data[item.address - source.address : item.end - source.address]
        if _sha256(data) != item.sha256:
            raise _modified(
                f"备份第 {item.index + 1} 段（0x{item.address:08X}）的内容与描述不符", meta_path, item.index
            )
        segments.append(Segment(item.address, data))
    return segments


def load_backup(path: str | Path) -> Backup:
    """Load a backup and check it completely: description, data file hashes, covered addresses and each
    range's hash. A HEX file's hash is checked before parsing, so the parser only sees files this format
    wrote; a BIN file is one range's bytes, so its hash is the range's."""
    meta_path = metadata_file(path)
    metadata, raw = _metadata(meta_path)
    ranges = _ranges(metadata, meta_path)
    kind, files = _data(metadata, ranges, meta_path)
    contents = []
    for item in files:
        file = Path(item.path)
        if not file.is_file():
            raise _invalid(f"找不到备份数据文件：{file.name}", meta_path)
        try:
            contents.append(read_limited(file))
        except ToolError as exc:
            raise _invalid(str(exc), meta_path) from exc
    if kind == "ihex":
        segments = _hex_segments(contents[0], files[0], ranges, meta_path)
    else:
        segments = []
        for item, file, content in zip(ranges, files, contents):
            if len(content) != file.size or _sha256(content) != file.sha256:
                raise _modified(
                    f"备份第 {item.index + 1} 段（0x{item.address:08X}）的数据文件 {file.name} "
                    "与描述记录的 SHA256 不符，文件可能在备份后被修改",
                    meta_path,
                    item.index,
                )
            segments.append(Segment(item.address, content))
    return Backup(
        backup_stem(meta_path),
        str(meta_path),
        metadata,
        _sha256(raw),
        kind,
        files,
        ranges,
        tuple(segments),
    )
