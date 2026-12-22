from __future__ import annotations

import math
from dataclasses import asdict, dataclass, field
from threading import Event
from typing import Callable

from .errors import Cancelled, ToolError
from .probes import DEFAULT_BACKEND, DEFAULT_PROBE_TYPE, identity

__all__ = ["Cancelled", "ToolError"]  # Their home is core.errors; imported from here for compatibility.

ADDRESS_LIMIT = 1 << 32
MAX_TRANSFER = 16 * 1024 * 1024
# Built by OperationService on read and program, so every backend that offers those offers these too
# (docs/storage-api.md). Backends list them in info(), which RTT reconnection also reports.
STORAGE_CAPABILITIES = ("backup", "restore", "compare", "multi_image")


def number(value: str | int, label: str = "数值") -> int:
    if isinstance(value, bool) or not isinstance(value, (int, str)):
        raise ToolError(f"{label}必须是整数")
    try:
        result = int(str(value).strip(), 0) if isinstance(value, str) else int(value)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ToolError(f"{label}格式无效，请使用十进制或 0x 开头的十六进制") from exc
    if result < 0 or result >= ADDRESS_LIMIT:
        raise ToolError(f"{label}必须在 0 到 0xFFFFFFFF 之间")
    return result


def address_range(address: int, length: int, limit: int = MAX_TRANSFER) -> tuple[int, int]:
    address, length = number(address, "地址"), number(length, "长度")
    if length == 0 or length > limit:
        raise ToolError(f"长度必须在 1 到 {limit:,} 字节之间")
    if address + length > ADDRESS_LIMIT:
        raise ToolError("地址范围超过 32 位地址空间")
    return address, address + length


def hex_bytes(value: str) -> bytes:
    try:
        data = bytes.fromhex(value)
    except ValueError as exc:
        raise ToolError("数据必须是成对的十六进制字节，例如 01 02 A0 FF") from exc
    if not data or len(data) > MAX_TRANSFER:
        raise ToolError("写入数据不能为空，且不能超过 16 MiB")
    return data


@dataclass(frozen=True)
class ConnectionConfig:
    probe_id: str = ""
    target: str = "nrf54l"
    frequency: int = 10_000_000
    connect_mode: str = "attach"
    reset_type: str = "default"
    pack: str = ""
    # Appended so positional construction keeps its meaning; absent means the original CMSIS-DAP.
    # probe_id stays the complete serial number the driver reports.
    backend: str = DEFAULT_BACKEND
    probe_type: str = DEFAULT_PROBE_TYPE
    # Settings of the OpenOCD backend (docs/debug-api.md#连接参数); ignored by the other backends.
    openocd: dict = field(default_factory=dict, hash=False)

    @classmethod
    def from_dict(cls, data: dict) -> ConnectionConfig:
        backend, probe_type = identity(data)
        fields = [key for key in cls.__dataclass_fields__ if key not in {"backend", "probe_type", "openocd"}]
        cfg = cls(**{key: data[key] for key in fields if key in data})
        frequency = number(cfg.frequency, "SWD 时钟")
        if not 1_000 <= frequency <= 50_000_000:
            raise ToolError("SWD 时钟须在 1 kHz 到 50 MHz 之间，实际可用值取决于探针")
        if cfg.connect_mode not in {"attach", "halt", "under-reset", "pre-reset"}:
            raise ToolError("连接模式无效")
        if cfg.reset_type not in {"default", "hardware", "system", "core"}:
            raise ToolError("复位方式无效")
        if not isinstance(cfg.target, str) or not cfg.target.strip():
            raise ToolError("请选择目标芯片")
        if not isinstance(cfg.probe_id, str) or not cfg.probe_id:
            raise ToolError("请先刷新并选择探针")
        if not isinstance(cfg.pack, str):
            raise ToolError("CMSIS-Pack 路径无效")
        openocd = data.get("openocd") or {}
        if not isinstance(openocd, dict):
            raise ToolError("OpenOCD 设置无效")
        return cls(
            cfg.probe_id,
            cfg.target.strip(),
            frequency,
            cfg.connect_mode,
            cfg.reset_type,
            cfg.pack,
            backend,
            probe_type,
            dict(openocd),
        )

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass(frozen=True)
class Region:
    name: str
    start: int
    length: int
    kind: str
    readable: bool = True
    writable: bool = True
    erasable: bool = False
    blocksize: int = 0

    @property
    def end(self) -> int:
        return self.start + self.length

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass(frozen=True)
class Segment:
    address: int
    data: bytes

    @property
    def end(self) -> int:
        return self.address + len(self.data)


@dataclass(frozen=True)
class EraseUnit:
    address: int
    size: int
    region: str

    def to_dict(self) -> dict:
        return asdict(self)


class OperationContext:
    def __init__(self, cancel: Event | None = None, emit: Callable[[dict], None] | None = None):
        self.cancel = cancel or Event()
        self.emit = emit or (lambda event: None)
        self._last_progress: tuple[str, int] | None = None

    def check_cancel(self) -> None:
        if self.cancel.is_set():
            raise Cancelled("任务已在安全边界取消；写入或擦除若已开始，目标内容可能不完整")

    def progress(self, phase: str, fraction: float) -> None:
        percent = max(0, min(100, math.floor(fraction * 100)))
        if (phase, percent) != self._last_progress:
            self._last_progress = phase, percent
            self.emit({"event": "progress", "phase": phase, "value": percent})

    def log(self, message: str) -> None:
        self.emit({"event": "log", "level": "INFO", "message": message})
