from __future__ import annotations

import codecs
from dataclasses import asdict, dataclass
from pathlib import Path

from daplink_tools.core.models import MAX_TRANSFER, ToolError, address_range, number


def bounded(value, name: str, low: int, high: int) -> int:
    value = number(value, name)
    if not low <= value <= high:
        raise ToolError(f"{name}必须在 {low} 到 {high} 之间")
    return value


def storage_bytes(value) -> int:
    # A disk-space threshold is not a 32-bit target address (4 GiB and above are useful here).
    try:
        if isinstance(value, bool) or not isinstance(value, (int, str)):
            raise ValueError()
        result = int(value.strip(), 0) if isinstance(value, str) else value
        if not 0 <= result <= (1 << 63) - 1:
            raise ValueError()
        return result
    except ValueError as exc:
        raise ToolError("最低剩余空间必须是 0 到 9223372036854775807 之间的整数字节数") from exc


def codec_name(value) -> str:
    """The canonical name of a text encoding usable for incremental display decoding (RTT and serial)."""
    try:
        codec = codecs.lookup(value)
        # Binary-to-binary codecs are not useful as display text decoders.
        b"0".decode(codec.name, errors="replace")
        decoder = codecs.getincrementaldecoder(codec.name)(errors="replace")
        if not isinstance(decoder.decode(b""), str):
            raise LookupError()
        return codec.name
    except (LookupError, TypeError, ValueError) as exc:
        raise ToolError("请选择有效的文本编码，例如 utf-8、gb18030 或 latin-1") from exc


@dataclass(frozen=True)
class RttConfig:
    address: int | None = None
    elf: str = ""
    scan_start: int | None = None
    scan_size: int | None = None
    up_channels: tuple[int, ...] | None = None
    poll_interval_ms: int = 20
    search_timeout_ms: int = 10000
    auto_reconnect: bool = True
    encoding: str = "utf-8"
    record_dir: str = ""
    record_keep: bool = True
    record_text: bool = True
    record_raw: bool = True
    record_max_bytes: int = 10 * 1024 * 1024
    record_max_files: int = 0
    record_min_free_bytes: int = 512 * 1024 * 1024

    @classmethod
    def from_dict(cls, data: dict) -> RttConfig:
        if not isinstance(data, dict):
            raise ToolError("RTT 配置必须是对象")
        unknown = set(data) - set(cls.__dataclass_fields__)
        if unknown:
            raise ToolError(f"未知 RTT 配置：{', '.join(sorted(unknown))}")
        values = dict(data)
        for key in ("address", "scan_start", "scan_size"):
            if values.get(key) is not None:
                values[key] = number(values[key], key)
        if (values.get("scan_start") is None) != (values.get("scan_size") is None):
            raise ToolError("搜索起始地址和长度必须同时提供")
        if values.get("scan_start") is not None:
            address_range(values["scan_start"], values["scan_size"])
        for key in ("elf", "record_dir", "encoding"):
            if key in values and not isinstance(values[key], str):
                raise ToolError(f"{key} 必须是字符串")
        if values.get("up_channels") is not None:
            channels = values["up_channels"]
            if not isinstance(channels, (list, tuple)) or not channels:
                raise ToolError("上行通道必须是非空列表，或省略以接收全部通道")
            values["up_channels"] = tuple(dict.fromkeys(bounded(c, "通道", 0, 15) for c in channels))
        values["poll_interval_ms"] = bounded(values.get("poll_interval_ms", 20), "轮询间隔", 5, 1000)
        values["search_timeout_ms"] = bounded(values.get("search_timeout_ms", 10000), "搜索超时", 0, 300000)
        values["record_max_bytes"] = bounded(
            values.get("record_max_bytes", 10 * 1024 * 1024), "日志分卷大小", 1024, 1024 * 1024 * 1024
        )
        values["record_max_files"] = bounded(values.get("record_max_files", 0), "日志分卷数量", 0, 100)
        values["record_min_free_bytes"] = storage_bytes(
            values.get("record_min_free_bytes", 512 * 1024 * 1024)
        )
        for key in ("auto_reconnect", "record_keep", "record_text", "record_raw"):
            if not isinstance(values.get(key, True), bool):
                raise ToolError(f"{key} 必须是布尔值")
        if not values.get("record_text", True) and not values.get("record_raw", True):
            raise ToolError("文本日志与原始记录至少开启一项")
        values["encoding"] = codec_name(values.get("encoding", "utf-8"))
        return cls(**values)

    def to_dict(self) -> dict:
        return asdict(self)

    def symbol_address(self) -> int | None:
        """Resolve a real RTT symbol, without loading or executing the ELF."""
        if not self.elf:
            return None
        from elftools.elf.elffile import ELFFile
        from elftools.elf.sections import SymbolTableSection

        try:
            path = Path(self.elf)
            if path.stat().st_size > MAX_TRANSFER * 4:
                raise ToolError("ELF 文件不能超过 64 MiB")
            with path.open("rb") as stream:
                elf = ELFFile(stream)
                if elf.elfclass != 32 or not elf.little_endian:
                    raise ToolError("RTT 首版仅支持 32 位小端 ELF")
                for section in elf.iter_sections():
                    if isinstance(section, SymbolTableSection):
                        for symbol in section.get_symbol_by_name("_SEGGER_RTT") or []:
                            if symbol["st_shndx"] != "SHN_UNDEF":
                                return number(int(symbol["st_value"]), "RTT 符号地址")
        except ToolError:
            raise
        except Exception as exc:
            raise ToolError(f"读取 RTT ELF 符号失败：{exc}") from exc
        return None
