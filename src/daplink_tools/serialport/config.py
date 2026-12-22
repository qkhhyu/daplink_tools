"""Serial port settings (docs/serial-api.md#打开-serial_open)."""

from __future__ import annotations

from dataclasses import asdict, dataclass

from daplink_tools.core.models import ToolError
from daplink_tools.rtt.config import bounded, codec_name, storage_bytes

PARITIES = ("none", "even", "odd", "mark", "space")
FLOW_CONTROLS = ("none", "rtscts", "xonxoff")
NEWLINES = ("lf", "any")
BYTESIZES = (5, 6, 7, 8)
STOPBITS = (1, 1.5, 2)
# serial_set changes these on an open port; the record settings stay as they were at serial_open.
LIVE_FIELDS = (
    "baudrate",
    "bytesize",
    "parity",
    "stopbits",
    "flow_control",
    "dtr",
    "rts",
    "encoding",
    "newline",
    "auto_reopen",
    "write_timeout_ms",
)
PARITY_LETTERS = {"none": "N", "even": "E", "odd": "O", "mark": "M", "space": "S"}
FLOW_NAMES = {"none": "无", "rtscts": "RTS/CTS", "xonxoff": "XON/XOFF"}


def _choice(values: dict, key: str, choices: tuple, label: str):
    value = values.get(key)
    if isinstance(value, bool) or value not in choices:
        raise ToolError(f"{label}必须是 {'、'.join(map(str, choices))} 之一")
    return value


@dataclass(frozen=True)
class SerialConfig:
    baudrate: int = 115200
    bytesize: int = 8
    parity: str = "none"
    stopbits: float = 1
    flow_control: str = "none"
    dtr: bool = True
    rts: bool = True
    encoding: str = "utf-8"
    newline: str = "lf"
    auto_reopen: bool = True
    write_timeout_ms: int = 1000
    record_dir: str = ""
    record_keep: bool = True
    record_text: bool = True
    record_raw: bool = True
    record_max_bytes: int = 10 * 1024 * 1024
    record_max_files: int = 0
    record_min_free_bytes: int = 512 * 1024 * 1024

    @classmethod
    def from_dict(cls, data: dict) -> SerialConfig:
        if not isinstance(data, dict):
            raise ToolError("串口设置必须是对象")
        unknown = set(data) - set(cls.__dataclass_fields__)
        if unknown:
            raise ToolError(f"未知串口设置：{', '.join(sorted(unknown))}")
        values = {**asdict(cls()), **data}
        values["baudrate"] = bounded(values["baudrate"], "波特率", 50, 12_000_000)
        values["bytesize"] = _choice(values, "bytesize", BYTESIZES, "数据位")
        values["parity"] = _choice(values, "parity", PARITIES, "校验")
        stopbits = values["stopbits"]
        if isinstance(stopbits, bool) or not isinstance(stopbits, (int, float)) or stopbits not in STOPBITS:
            raise ToolError("停止位必须是 1、1.5 或 2")
        values["stopbits"] = int(stopbits) if stopbits in (1, 2) else 1.5
        values["flow_control"] = _choice(values, "flow_control", FLOW_CONTROLS, "流控")
        values["newline"] = _choice(values, "newline", NEWLINES, "分行方式")
        for key in ("dtr", "rts", "auto_reopen", "record_keep", "record_text", "record_raw"):
            if not isinstance(values[key], bool):
                raise ToolError(f"{key} 必须是布尔值")
        for key in ("encoding", "record_dir"):
            if not isinstance(values[key], str):
                raise ToolError(f"{key} 必须是字符串")
        values["encoding"] = codec_name(values["encoding"])
        values["write_timeout_ms"] = bounded(values["write_timeout_ms"], "写入超时", 100, 10000)
        values["record_max_bytes"] = bounded(
            values["record_max_bytes"], "日志分卷大小", 1024, 1024 * 1024 * 1024
        )
        values["record_max_files"] = bounded(values["record_max_files"], "日志分卷数量", 0, 100)
        values["record_min_free_bytes"] = storage_bytes(values["record_min_free_bytes"])
        if not values["record_text"] and not values["record_raw"]:
            raise ToolError("文本日志与原始记录至少开启一项")
        return cls(**values)

    def changed(self, params: dict) -> SerialConfig:
        """These settings with the live ones in ``params`` changed (serial_set)."""
        fixed = sorted(set(params) & (set(self.__dataclass_fields__) - set(LIVE_FIELDS)))
        if fixed:
            raise ToolError(f"打开后不能修改记录设置：{', '.join(fixed)}；保留与否用 serial_record")
        unknown = set(params) - set(LIVE_FIELDS)
        if unknown:
            raise ToolError(f"未知串口设置：{', '.join(sorted(unknown))}")
        return SerialConfig.from_dict({**self.to_dict(), **params})

    def to_dict(self) -> dict:
        return asdict(self)

    def line(self) -> str:
        """``115200 8N1``, with the flow control when there is one."""
        text = f"{self.baudrate} {self.bytesize}{PARITY_LETTERS[self.parity]}{self.stopbits}"
        return text if self.flow_control == "none" else f"{text} · {FLOW_NAMES[self.flow_control]}"
