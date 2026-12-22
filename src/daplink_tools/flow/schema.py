"""Flow files v1 (docs/flow-api.md#流程文件-v1): closed-schema validation, the canonical hash and step labels.

No Qt and no hardware access: the desktop UI, the command line and the worker all validate with this module.
"""

from __future__ import annotations

import hashlib
import json
import re

from daplink_tools.core.errors import ToolError
from daplink_tools.core.models import MAX_TRANSFER
from daplink_tools.rtt.config import RttConfig, codec_name

FORMAT = "daplink-tools/flow"
VERSION = 1

MAX_NAME = 64
MAX_DESCRIPTION = 1000
MAX_LABEL = 64
MIN_STEPS, MAX_STEPS = 1, 64
MAX_CONDITIONS = 16
MAX_PATTERN = 256
MAX_GROUPS = 9  # Regex groups written into the report; a pattern may have more, only the first nine are kept.
MAX_FILES = 16
MAX_SEND_BYTES = 4096
MAX_PATH = 4096
MAX_PORT = 256
MAX_RTT_SOURCES = 1
MAX_SERIAL_SOURCES = 4
MAX_CHANNEL = 15
ADDRESS_MAX = 0xFFFFFFFF
FLOW_TIMEOUT_MS = (1000, 86_400_000)
DEFAULT_FLOW_TIMEOUT_MS = 600_000
WAIT_TIMEOUT_MS = (1, 3_600_000)
DEFAULT_WAIT_TIMEOUT_MS = 10_000
OBSERVE_MS = (1, 3_600_000)
DELAY_MS = (0, 600_000)
SEARCH_TIMEOUT_MS = (0, 300_000)
POLL_INTERVAL_MS = (5, 1000)
BAUDRATE = (50, 12_000_000)
BYTESIZE = (5, 8)
SOURCE_NAME = re.compile(r"[a-z][a-z0-9_]{0,15}")

STEP_TYPES = ("program", "reset", "wait", "observe", "send", "delay")
TOP_FIELDS = (
    "format",
    "version",
    "name",
    "description",
    "sources",
    "fail",
    "steps",
    "on_failure",
    "timeout_ms",
    "record",
)
CONDITION_FIELDS = ("contains", "regex", "ignore_case")
STEP_FIELDS = {
    "program": ("files", "preserve", "reset_before", "run_after"),
    "reset": ("halt",),
    "wait": ("source", "channel", "match", "fail", "timeout_ms"),
    "observe": ("source", "channel", "duration_ms", "fail"),
    "send": ("source", "channel", "text", "hex"),
    "delay": ("ms",),
}
STEP_REQUIRED = {
    "program": ("files",),
    "reset": (),
    "wait": ("source", "match"),
    "observe": ("source", "duration_ms"),
    "send": ("source",),
    "delay": ("ms",),
}
RTT_FIELDS = (
    "address",
    "elf",
    "scan_start",
    "scan_size",
    "up_channels",
    "search_timeout_ms",
    "poll_interval_ms",
    "encoding",
)
RTT_DEFAULTS = {name: getattr(RttConfig(), name) for name in RTT_FIELDS}  # The same defaults as rtt_start.
SERIAL_FIELDS = (
    "port",
    "baudrate",
    "bytesize",
    "parity",
    "stopbits",
    "flow_control",
    "dtr",
    "rts",
    "encoding",
    "newline",
)
SERIAL_DEFAULTS = {  # docs/serial-api.md#打开-serial_open
    "baudrate": 115200,
    "bytesize": 8,
    "parity": "none",
    "stopbits": 1,
    "flow_control": "none",
    "dtr": True,
    "rts": True,
    "encoding": "utf-8",
    "newline": "lf",
}
PARITIES = ("none", "even", "odd", "mark", "space")
FLOW_CONTROLS = ("none", "rtscts", "xonxoff")
NEWLINES = ("lf", "any")
STOPBITS = (1, 1.5, 2)
_HEX_BYTE = re.compile(r"[0-9A-Fa-f]{2}")
_ESCAPES = {"\\": "\\\\", "\r": "\\r", "\n": "\\n", "\t": "\\t"}


class _Invalid(Exception):
    def __init__(self, path: str, message: str):
        super().__init__(message)
        self.path, self.message = path, message


def invalid(path: str, message: str) -> ToolError:
    """The FLOW_INVALID error for the field at ``path`` (docs/flow-api.md#错误码)."""
    where = f"{path}：" if path else ""
    return ToolError(
        f"流程无效：{where}{message}", code="FLOW_INVALID", details={"path": path, "message": message}
    )


def validate(flow: dict) -> dict:
    """A normalized deep copy of ``flow`` with every default filled; FLOW_INVALID when it breaks the contract.

    The result validates again to itself. Numbers become ints, conditions get ``ignore_case``, steps on a
    source get ``channel`` (None where it does not apply), hex payloads become ``"01 0A FF"``. A step's
    ``label`` stays absent when the flow has none: use step_label().
    """
    try:
        return _flow(flow)
    except _Invalid as exc:
        raise invalid(exc.path, exc.message) from None


def canonical_json(flow: dict) -> bytes:
    """The input of flow_sha256: sorted keys, no whitespace, non-ASCII kept, UTF-8."""
    text = json.dumps(flow, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return text.encode("utf-8", "surrogatepass")


def flow_sha256(flow: dict) -> str:
    return hashlib.sha256(canonical_json(flow)).hexdigest()


def escape_text(text: str) -> str:
    """Control characters as escapes (``selftest\\r\\n``) for labels and reports; other text unchanged."""
    out = []
    for char in text:
        code = ord(char)
        if char in _ESCAPES:
            out.append(_ESCAPES[char])
        elif code < 0x20 or 0x7F <= code <= 0x9F:
            out.append(f"\\x{code:02x}")
        else:
            out.append(char)
    return "".join(out)


def format_seconds(ms) -> str:
    """1500 → ``1.5``, 3000 → ``3``."""
    try:
        value = int(ms, 0) if isinstance(ms, str) else int(ms)
    except (TypeError, ValueError):
        return str(ms)
    return f"{value / 1000:.3f}".rstrip("0").rstrip(".")


def clip(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[: limit - 1] + "…"


def step_label(step: dict, sources: dict | None = None) -> str:
    """The step's ``label``, or one generated from its type and fields (``等待 RTT 0：RTT ready``).

    Pass the flow's ``sources`` so that RTT sources are named by kind. Without them a step is shown as RTT
    when it has a channel or its source is called ``rtt``. Generated labels have at most MAX_LABEL characters.
    """
    label = step.get("label")
    if isinstance(label, str) and label:
        return label
    kind = step.get("type")
    if kind == "program":
        files = [item for item in step.get("files") or [] if isinstance(item, dict)]
        names = [re.split(r"[\\/]", str(item.get("path", "")))[-1] for item in files]
        if not names:
            return "烧录"
        text = f"烧录 {names[0]}" if len(names) == 1 else f"烧录 {names[0]} 等 {len(names)} 个文件"
        return clip(text, MAX_LABEL)
    if kind == "reset":
        return "复位并暂停" if step.get("halt") else "复位"
    if kind == "delay":
        return f"延时 {format_seconds(step.get('ms', 0))} 秒"
    where = _where(step, sources)
    if kind == "wait":
        match = step.get("match") if isinstance(step.get("match"), dict) else {}
        pattern = match.get("contains", match.get("regex", ""))
        return clip(f"等待 {where}：{pattern}", MAX_LABEL)
    if kind == "observe":
        return clip(f"观察 {where} {format_seconds(step.get('duration_ms', 0))} 秒", MAX_LABEL)
    if kind == "send":
        if "hex" in step:
            return clip(f"发送到 {where}：十六进制 {step['hex']}", MAX_LABEL)
        return clip(f"发送到 {where}：{escape_text(str(step.get('text', '')))}", MAX_LABEL)
    return str(kind)


def _where(step: dict, sources: dict | None) -> str:
    name = str(step.get("source", ""))
    channel = step.get("channel")
    if sources and isinstance(sources.get(name), dict):
        rtt = sources[name].get("kind") == "rtt"
    else:
        rtt = channel is not None or name == "rtt"
    if not rtt:
        return name
    if channel is None and step.get("type") == "send":
        channel = 0  # The default down channel.
    return "RTT" if channel is None else f"RTT {channel}"


# Validation. Each helper raises _Invalid(path, message); validate() turns it into FLOW_INVALID.


def _key(path: str, key) -> str:
    return f"{path}.{key}" if path else str(key)


def _name(path: str) -> str:
    return path.rsplit(".", 1)[-1]


def _show(value) -> str:
    return value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, default=repr)


def _closed(value: dict, path: str, allowed: tuple, required: tuple = ()):
    for key in value:
        if key not in allowed:
            raise _Invalid(_key(path, key), f"未知字段 {key}")
    for key in required:
        if key not in value:
            raise _Invalid(_key(path, key), f"缺少字段 {key}")


def _integer(value, path: str, low: int, high: int, address: bool = False) -> int:
    name = _name(path)
    if isinstance(value, bool) or not isinstance(value, (int, str)):
        raise _Invalid(path, f"{name} 必须是整数")
    if isinstance(value, str):
        try:
            value = int(value.strip(), 0)
        except ValueError:
            raise _Invalid(path, f"{name} 格式无效，请使用十进制或 0x 开头的十六进制") from None
    if not low <= value <= high:
        shown = f"0x{high:X}" if address else str(high)
        raise _Invalid(path, f"{name} 必须在 {low} 到 {shown} 之间")
    return value


def _boolean(value, path: str) -> bool:
    if not isinstance(value, bool):
        raise _Invalid(path, f"{_name(path)} 必须是 true 或 false")
    return value


def _string(value, path: str, low: int, high: int) -> str:
    name = _name(path)
    if not isinstance(value, str):
        raise _Invalid(path, f"{name} 必须是字符串")
    if not low <= len(value) <= high:
        raise _Invalid(path, f"{name} 需要 {low} 到 {high} 个字符" if low else f"{name} 最多 {high} 个字符")
    return value


def _choice(value, path: str, choices: tuple) -> str:
    if not isinstance(value, str) or value not in choices:
        raise _Invalid(path, f"{_name(path)} 必须是 {'、'.join(choices)} 之一")
    return value


def _list(value, path: str, low: int, high: int, unit: str) -> list:
    name = _name(path)
    if not isinstance(value, list):
        raise _Invalid(path, f"{name} 必须是列表")
    if not low <= len(value) <= high:
        raise _Invalid(
            path, f"{name} 需要 {low} 到 {high} 个{unit}" if low else f"{name} 最多 {high} 个{unit}"
        )
    return value


def _encoding(value, path: str) -> str:
    if not isinstance(value, str):
        raise _Invalid(path, "encoding 必须是字符串")
    try:
        return codec_name(value)
    except ToolError as exc:
        raise _Invalid(path, str(exc)) from None


def _flow(flow) -> dict:
    if not isinstance(flow, dict):
        raise _Invalid("", "流程必须是 JSON 对象")
    if "format" not in flow:
        raise _Invalid("format", "缺少字段 format")
    if flow["format"] != FORMAT:
        raise _Invalid("format", f"不是流程文件：format 应为 {FORMAT}")
    if "version" not in flow:
        raise _Invalid("version", "缺少字段 version")
    version = flow["version"]
    if isinstance(version, bool) or not isinstance(version, int) or version != VERSION:
        raise _Invalid("version", f"不支持的流程版本 {_show(version)}")
    _closed(flow, "", TOP_FIELDS, ("name", "steps"))
    result = {"format": FORMAT, "version": VERSION}
    result["name"] = _string(flow["name"], "name", 1, MAX_NAME)
    result["description"] = _string(flow.get("description", ""), "description", 0, MAX_DESCRIPTION)
    sources = result["sources"] = _sources(flow.get("sources", {}))
    flow_fail = result["fail"] = _conditions(flow.get("fail", []), "fail")
    steps = _list(flow["steps"], "steps", MIN_STEPS, MAX_STEPS, "步骤")
    result["steps"] = [_step(step, f"steps[{i}]", sources, bool(flow_fail)) for i, step in enumerate(steps)]
    result["on_failure"] = _on_failure(flow.get("on_failure", {}))
    timeout = flow.get("timeout_ms", DEFAULT_FLOW_TIMEOUT_MS)
    result["timeout_ms"] = _integer(timeout, "timeout_ms", *FLOW_TIMEOUT_MS)
    result["record"] = _boolean(flow.get("record", True), "record")
    return result


def _sources(value) -> dict:
    if not isinstance(value, dict):
        raise _Invalid("sources", "sources 必须是对象")
    result, counts = {}, {"rtt": 0, "serial": 0}
    for name, source in value.items():
        path = f"sources.{name}"
        if not isinstance(name, str) or not SOURCE_NAME.fullmatch(name):
            raise _Invalid(
                path, f"来源名 {name} 无效：以小写字母开头，只含小写字母、数字和下划线，最多 16 个字符"
            )
        if not isinstance(source, dict):
            raise _Invalid(path, f"来源 {name} 必须是对象")
        if "kind" not in source:
            raise _Invalid(f"{path}.kind", "缺少字段 kind")
        kind = source["kind"]
        if kind == "rtt":
            counts["rtt"] += 1
            if counts["rtt"] > MAX_RTT_SOURCES:
                raise _Invalid(path, "最多一个 RTT 来源")
            result[name] = _rtt_source(source, path)
        elif kind == "serial":
            counts["serial"] += 1
            if counts["serial"] > MAX_SERIAL_SOURCES:
                raise _Invalid(path, f"最多 {MAX_SERIAL_SOURCES} 个串口来源")
            result[name] = _serial_source(source, path)
        else:
            raise _Invalid(f"{path}.kind", f"未知来源类型 {_show(kind)}，应为 rtt 或 serial")
    return result


def _rtt_source(source: dict, path: str) -> dict:
    _closed(source, path, ("kind",) + RTT_FIELDS)
    result = {"kind": "rtt", **RTT_DEFAULTS}
    for key in ("address", "scan_start", "scan_size"):
        if source.get(key) is not None:
            result[key] = _integer(source[key], f"{path}.{key}", 0, ADDRESS_MAX, address=True)
    if (result["scan_start"] is None) != (result["scan_size"] is None):
        missing = "scan_size" if result["scan_size"] is None else "scan_start"
        raise _Invalid(f"{path}.{missing}", "scan_start 与 scan_size 必须同时提供")
    if result["scan_start"] is not None:
        if not 1 <= result["scan_size"] <= MAX_TRANSFER:
            raise _Invalid(f"{path}.scan_size", f"scan_size 必须在 1 到 {MAX_TRANSFER} 之间")
        if result["scan_start"] + result["scan_size"] > ADDRESS_MAX + 1:
            raise _Invalid(f"{path}.scan_size", "搜索范围超过 32 位地址空间")
    result["elf"] = _string(source.get("elf", ""), f"{path}.elf", 0, MAX_PATH)
    channels = source.get("up_channels")
    if channels is not None:
        _list(channels, f"{path}.up_channels", 1, MAX_CHANNEL + 1, "通道")
        result["up_channels"] = list(
            dict.fromkeys(
                _integer(channel, f"{path}.up_channels[{i}]", 0, MAX_CHANNEL)
                for i, channel in enumerate(channels)
            )
        )
    for key, bounds in (("search_timeout_ms", SEARCH_TIMEOUT_MS), ("poll_interval_ms", POLL_INTERVAL_MS)):
        result[key] = _integer(source.get(key, RTT_DEFAULTS[key]), f"{path}.{key}", *bounds)
    result["encoding"] = _encoding(source.get("encoding", RTT_DEFAULTS["encoding"]), f"{path}.encoding")
    return result


def _serial_source(source: dict, path: str) -> dict:
    _closed(source, path, ("kind",) + SERIAL_FIELDS, ("port",))
    values = {**SERIAL_DEFAULTS, **source}
    result = {"kind": "serial", "port": _string(source["port"], f"{path}.port", 1, MAX_PORT)}
    result["baudrate"] = _integer(values["baudrate"], f"{path}.baudrate", *BAUDRATE)
    result["bytesize"] = _integer(values["bytesize"], f"{path}.bytesize", *BYTESIZE)
    result["parity"] = _choice(values["parity"], f"{path}.parity", PARITIES)
    stopbits = values["stopbits"]
    if isinstance(stopbits, bool) or not isinstance(stopbits, (int, float)) or stopbits not in STOPBITS:
        raise _Invalid(f"{path}.stopbits", "stopbits 必须是 1、1.5 或 2")
    result["stopbits"] = 1.5 if stopbits == 1.5 else int(stopbits)
    result["flow_control"] = _choice(values["flow_control"], f"{path}.flow_control", FLOW_CONTROLS)
    result["dtr"] = _boolean(values["dtr"], f"{path}.dtr")
    result["rts"] = _boolean(values["rts"], f"{path}.rts")
    result["encoding"] = _encoding(values["encoding"], f"{path}.encoding")
    result["newline"] = _choice(values["newline"], f"{path}.newline", NEWLINES)
    return result


def _conditions(value, path: str) -> list[dict]:
    items = _list(value, path, 0, MAX_CONDITIONS, "条件")
    return [_condition(item, f"{path}[{i}]") for i, item in enumerate(items)]


def _condition(value, path: str) -> dict:
    if not isinstance(value, dict):
        raise _Invalid(path, '条件必须是对象，例如 {"contains": "ready"}')
    _closed(value, path, CONDITION_FIELDS)
    if "contains" in value and "regex" in value:
        raise _Invalid(path, "条件只能有 contains 或 regex 其中一个")
    if "contains" not in value and "regex" not in value:
        raise _Invalid(path, "条件需要 contains 或 regex")
    key = "regex" if "regex" in value else "contains"
    text = _string(value[key], f"{path}.{key}", 1, MAX_PATTERN)
    ignore_case = _boolean(value.get("ignore_case", False), f"{path}.ignore_case")
    if key == "regex":
        try:
            re.compile(text, re.IGNORECASE if ignore_case else 0)
        except (re.error, OverflowError, RecursionError, ValueError) as exc:
            raise _Invalid(f"{path}.regex", f"正则表达式无效：{exc}") from None
    return {key: text, "ignore_case": ignore_case}


def _step(value, path: str, sources: dict, flow_fail: bool) -> dict:
    if not isinstance(value, dict):
        raise _Invalid(path, "步骤必须是对象")
    if "type" not in value:
        raise _Invalid(f"{path}.type", "缺少字段 type")
    kind = value["type"]
    if not isinstance(kind, str) or kind not in STEP_FIELDS:
        raise _Invalid(f"{path}.type", f"未知步骤类型 {_show(kind)}，应为 {'、'.join(STEP_TYPES)} 之一")
    _closed(value, path, ("type", "label") + STEP_FIELDS[kind], STEP_REQUIRED[kind])
    result = {"type": kind}
    if "label" in value:
        result["label"] = _string(value["label"], f"{path}.label", 0, MAX_LABEL)
    if kind == "program":
        files = _list(value["files"], f"{path}.files", 1, MAX_FILES, "镜像")
        result["files"] = [_image(item, f"{path}.files[{i}]") for i, item in enumerate(files)]
        for key in ("preserve", "reset_before", "run_after"):
            result[key] = _boolean(value.get(key, True), f"{path}.{key}")
    elif kind == "reset":
        result["halt"] = _boolean(value.get("halt", False), f"{path}.halt")
    elif kind == "delay":
        result["ms"] = _integer(value["ms"], f"{path}.ms", *DELAY_MS)
    else:
        name = value["source"]
        if not isinstance(name, str):
            raise _Invalid(f"{path}.source", "source 必须是字符串")
        if name not in sources:
            raise _Invalid(f"{path}.source", f"没有名为 {name} 的来源")
        result["source"] = name
        result["channel"] = _channel(value, path, name, sources[name], up=kind != "send")
        if kind == "wait":
            result["match"] = _condition(value["match"], f"{path}.match")
            result["fail"] = _conditions(value.get("fail", []), f"{path}.fail")
            timeout = value.get("timeout_ms", DEFAULT_WAIT_TIMEOUT_MS)
            result["timeout_ms"] = _integer(timeout, f"{path}.timeout_ms", *WAIT_TIMEOUT_MS)
        elif kind == "observe":
            result["duration_ms"] = _integer(value["duration_ms"], f"{path}.duration_ms", *OBSERVE_MS)
            result["fail"] = _conditions(value.get("fail", []), f"{path}.fail")
            if not result["fail"] and not flow_fail:
                raise _Invalid(path, "observe 至少需要一个失败条件")
        else:
            if ("text" in value) == ("hex" in value):
                text = "send 只能有 text 或 hex 其中一个" if "text" in value else "send 需要 text 或 hex"
                raise _Invalid(path, text)
            if "text" in value:
                result["text"] = _string(value["text"], f"{path}.text", 1, MAX_SEND_BYTES)
            else:
                result["hex"] = _hex(value["hex"], f"{path}.hex")
    return result


def _image(value, path: str) -> dict:
    if not isinstance(value, dict):
        raise _Invalid(path, '镜像必须是对象，例如 {"path": "build/app.hex"}')
    _closed(value, path, ("path", "base_address"), ("path",))
    image = {"path": _string(value["path"], f"{path}.path", 1, MAX_PATH)}
    if value.get("base_address") is not None:
        image["base_address"] = _integer(value["base_address"], f"{path}.base_address", 0, ADDRESS_MAX, True)
    return image


def _channel(value: dict, path: str, name: str, source: dict, up: bool) -> int | None:
    where = f"{path}.channel"
    channel = value.get("channel")
    if source["kind"] != "rtt":
        if channel is not None:
            raise _Invalid(where, "channel 只能用于 RTT 来源")
        return None
    if channel is None:
        return None if up else 0  # Waits read any up channel; sends go to down channel 0.
    channel = _integer(channel, where, 0, MAX_CHANNEL)
    allowed = source.get("up_channels")
    if up and allowed is not None and channel not in allowed:
        raise _Invalid(where, f"通道 {channel} 不在来源 {name} 的 up_channels 中")
    return channel


def _hex(value, path: str) -> str:
    if not isinstance(value, str):
        raise _Invalid(path, "hex 必须是字符串")
    tokens = value.split()
    if not tokens or not all(_HEX_BYTE.fullmatch(token) for token in tokens):
        raise _Invalid(path, "hex 必须是空格分隔的两位十六进制字节，例如 01 02 A0 FF")
    if len(tokens) > MAX_SEND_BYTES:
        raise _Invalid(path, f"hex 最多 {MAX_SEND_BYTES} 个字节")
    return " ".join(token.upper() for token in tokens)


def _on_failure(value) -> dict:
    if not isinstance(value, dict):
        raise _Invalid("on_failure", "on_failure 必须是对象")
    _closed(value, "on_failure", ("snapshot", "keep_halted"))
    return {
        "snapshot": _boolean(value.get("snapshot", True), "on_failure.snapshot"),
        "keep_halted": _boolean(value.get("keep_halted", False), "on_failure.keep_halted"),
    }
