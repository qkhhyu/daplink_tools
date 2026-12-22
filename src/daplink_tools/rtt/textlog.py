"""Qt-free terminal text, incremental ANSI handling and append-only RTT log formatting."""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

MAX_LINE = 4000
MAX_ESCAPE = 1024  # Malformed terminal strings must not hide an unbounded amount of log text.
_CONTROL = re.compile(r"[\x00-\x08\x0b-\x1a\x1c-\x1f\x7f]")
COLORS = dict(zip(range(30, 38), ("black", "red", "green", "yellow", "blue", "magenta", "cyan", "white")))
COLORS.update({code + 60: f"bright_{name}" for code, name in list(COLORS.items())})


class AnsiState:
    """Same SGR spans as the terminal, carrying incomplete escapes between packets."""

    def __init__(self):
        self.color: str | None = None
        self.bold = False
        self._mode = ""
        self._parameters = ""
        self._string_mode = ""
        self._payload = ""
        self._escape_length = 0

    def feed(self, text: str) -> list[tuple[str, str | None, bool]]:
        if not self._mode and "\x1b" not in text:
            return [(text, self.color, self.bold)] if text else []
        spans, plain = [], []

        def flush():
            if plain:
                spans.append(("".join(plain), self.color, self.bold))
                plain.clear()

        for char in text:
            if self._mode and (char in "\r\n" or self._escape_length >= MAX_ESCAPE):
                plain.append(self.finish())
            if self._mode:
                self._escape_length += 1
            if not self._mode:
                if char == "\x1b":
                    flush()
                    self._mode = "escape"
                    self._payload, self._escape_length = "", 0
                else:
                    plain.append(char)
            elif self._mode == "escape":
                if char == "[":
                    self._mode, self._parameters = "csi", ""
                elif char in "]PX^_":
                    self._mode = "osc" if char == "]" else "string"
                    self._payload = ""
                elif " " <= char <= "/":
                    self._mode = "intermediate"
                elif char != "\x1b":
                    self._mode = ""  # Single-character ESC commands, e.g. save cursor.
                    if char not in "78DEHMNOZc=><":
                        plain.append(char)  # A stray ESC before ordinary text is not a command.
            elif self._mode == "intermediate":
                if "0" <= char <= "~":
                    self._mode = ""
            elif self._mode == "csi":
                if "@" <= char <= "~":
                    if char == "m" and len(self._parameters) <= 256:
                        self._sgr(self._parameters)
                    self._mode, self._parameters = "", ""
                else:
                    self._parameters += char
            elif self._mode in {"osc", "string"}:
                if char == "\x07" and self._mode == "osc":
                    self._mode = ""
                elif char == "\x1b":
                    self._string_mode, self._mode = self._mode, "string_escape"
                    self._payload += char
                else:
                    self._payload += char
            elif self._mode == "string_escape":
                if char == "\\":
                    self._mode = ""
                elif char != "\x1b":
                    self._mode = self._string_mode
                    self._payload += char
        flush()
        return spans

    def finish(self) -> str:
        """Recover pending text at a line/idle/stream boundary, dropping an incomplete ESC prefix."""
        pending = self._parameters if self._mode == "csi" else self._payload if self._mode else ""
        self._mode = self._parameters = self._string_mode = self._payload = ""
        self._escape_length = 0
        return pending.replace("\x1b", "")

    def _sgr(self, parameters: str):
        codes = [int(code) if code.isdigit() else 0 for code in parameters.split(";")] if parameters else [0]
        index = 0
        while index < len(codes):
            code = codes[index]
            if code == 0:
                self.color, self.bold = None, False
            elif code == 1:
                self.bold = True
            elif code == 22:
                self.bold = False
            elif code == 39:
                self.color = None
            elif code in COLORS:
                self.color = COLORS[code]
            elif code in (38, 48):
                index += 2 if index + 1 < len(codes) and codes[index + 1] == 5 else 4
            index += 1


def local_time(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone()


def stamp(time: datetime, date: bool = False) -> str:
    return f"{time:%Y-%m-%d }" + stamp(time) if date else f"{time:%H:%M:%S}.{time.microsecond // 1000:03d}"


def format_text_header(header: dict, *, from_raw: bool = False) -> str:
    """Public text header formatter for live files and JSONL exports; no files or Qt required.

    ``header`` is an ``rtt_record_header`` event. ``from_raw=True`` labels a reconstructed export
    and omits the per-volume suffix. Missing or damaged metadata uses readable fallbacks.
    """
    config = header.get("config") if isinstance(header.get("config"), dict) else {}
    connection = header.get("connection") if isinstance(header.get("connection"), dict) else {}
    try:
        started = local_time(str(header.get("started_at")))
        zone = started.strftime("%z")
        start = f"{stamp(started, date=True)} {zone[:3]}:{zone[3:]}"
    except (TypeError, ValueError, OverflowError):
        start = "未知"
    channels = config.get("up_channels")
    channels = "、".join(map(str, channels)) if isinstance(channels, (list, tuple)) and channels else "全部"
    address, scan, size = config.get("address"), config.get("scan_start"), config.get("scan_size")
    locate = "自动扫描 RAM"
    if type(address) is int:
        locate = f"控制块地址 0x{address:08X}"
    elif config.get("elf"):
        locate = f"ELF 符号 _SEGGER_RTT（{Path(str(config['elf'])).name}）"
    elif type(scan) is int and type(size) is int:
        locate = f"扫描 0x{scan:08X} + {size} 字节"
    title = "# DAPLink Tools RTT 日志" + ("（由原始记录 .jsonl 生成）" if from_raw else "")
    volume = header.get("volume")
    suffix = f"（第 {volume} 卷）" if not from_raw and type(volume) is int and volume > 0 else ""
    return (
        f"{title}\n"
        f"# 采集 ID：{header.get('stream_id', '')}{suffix}\n"
        f"# 开始时间：{start}\n"
        f"# 探针：{connection.get('probe_id', '')} · 目标：{connection.get('target', '')}"
        f" · 连接方式：{connection.get('connect_mode', '')}\n"
        f"# 定位：{locate} · 接收通道：{channels} · 编码：{config.get('encoding', 'utf-8')}\n"
        "# 时间为主机接收或写入时间（本地时区），不是固件时间戳\n"
    )


def channel_column(direction: str, channel: int | None) -> str:
    return " ·   " if channel is None else f"{channel:>2}" + (" › " if direction == "down" else "   ")


def sent_text(raw: bytes, encoding: str) -> tuple[str, bool]:
    try:
        text = raw.decode(encoding, "strict")
        if all(c.isprintable() or c in "\r\n\t" for c in text):
            return text, False
    except UnicodeError:
        pass
    return "HEX " + raw[:64].hex(" ").upper() + (" …" if len(raw) > 64 else ""), True


SEARCH_NOTES = {
    "user": "恢复采集，重新查找控制块…",
    "control_block_changed": "控制块已变化（目标可能已复位），重新查找…",
    "reconnected": "已重新连接同一探针，重新查找控制块…",
}
STOP_NOTES = {
    "user": "采集已停止",
    "connect": "重新连接目标，采集已停止",
    "disconnect": "目标已断开，采集已停止",
    "shutdown": "后端退出，采集已停止",
    "worker_exit": "后端已停止，采集已结束",
}


class StateNotes:
    def __init__(self):
        self.binding = None
        self.operation = False

    def note(self, event: dict) -> str:
        if event["event"] == "rtt_warning":
            return str(event.get("message", ""))
        if event["event"] != "rtt_state":
            return ""
        state, reason, error = event.get("state"), event.get("reason"), event.get("error") or ""
        operation, self.operation = self.operation, reason in ("operation", "operation_complete")
        if state == "running":

            def names(key):
                return (
                    "、".join(f"{c['index']} {c.get('name') or ''}".strip() for c in event.get(key, []))
                    or "无"
                )

            address = f"0x{event.get('address') or 0:08X}"
            layout = (address, names("up_channels"), names("down_channels"))
            generation = event.get("generation", 0)
            if layout == self.binding:
                text = f"已重新找到控制块 {address}（第 {generation} 次定位）"
            elif self.binding:
                text = (
                    f"控制块已变化：{address} · 上行 {layout[1]} · 下行 {layout[2]}（第 {generation} 次定位）"
                )
            else:
                text = f"已找到控制块 {address} · 上行 {layout[1]} · 下行 {layout[2]}"
            self.binding = layout
            return text
        if state == "searching":
            return SEARCH_NOTES.get(reason, "")
        if state == "paused":
            if reason == "operation":
                return "" if operation else "前台操作进行中，暂停采集"
            if reason == "operation_failed":
                return "前台操作失败或已取消，采集保持暂停；不会自动让 CPU 运行"
            if reason == "resume_failed":
                return f"自动恢复采集失败：{error}"
            return "已暂停采集。CPU 继续运行，目标缓冲区写满后新的输出可能丢失或阻塞固件"
        if state == "disconnected":
            if reason == "transport_lost":
                waiting = (
                    "；每秒尝试重连同一探针"
                    if (event.get("config") or {}).get("auto_reconnect")
                    else "；未开启自动重连"
                )
                return f"探针连接中断：{error or '传输失败'}{waiting}"
            if reason == "waiting_for_same_probe":
                return f"等待同一探针重新连接：{error}"
        if state == "error":
            title = "未找到 RTT 控制块" if reason == "search_timeout" else "RTT 采集出错"
            return f"{title}：{error}"
        if state == "stopped" and reason:
            return STOP_NOTES.get(reason, "采集已停止")
        return ""


@dataclass
class Line:
    time: datetime
    direction: str
    channel: int | None
    text: str = ""
    last: float = 0
    column: str | None = None  # Five characters replacing the channel column (serial logs have no channel).

    def format(self) -> str:
        column = channel_column(self.direction, self.channel) if self.column is None else self.column
        return stamp(self.time, date=True) + "  " + column + self.text + "\n"


class TextLog:
    """Independent lines per direction/channel; no display history is retained."""

    def __init__(self):
        self.pending: dict[tuple, Line] = {}
        self.ansi: dict[tuple, AnsiState] = {}
        self.notes = StateNotes()
        self._split_end: set[tuple] = set()

    def flush(self, idle_at: float | None = None) -> list[Line]:
        lines = []
        for key, line in list(self.pending.items()):
            if idle_at is None or idle_at >= line.last + 1:
                ansi = self.ansi.get(key)
                if ansi:
                    line.text += _CONTROL.sub("", ansi.finish().replace("\r", ""))
                if idle_at is not None and not line.text:
                    continue
                while len(line.text) > MAX_LINE:
                    lines.append(
                        Line(
                            line.time,
                            line.direction,
                            line.channel,
                            line.text[:MAX_LINE],
                            line.last,
                            line.column,
                        )
                    )
                    line.text = line.text[MAX_LINE:]
                if line.text:
                    lines.append(line)
                del self.pending[key]
        return sorted(lines, key=lambda line: line.time)

    def feed(self, event: dict, now: float) -> list[Line]:
        kind = event["event"]
        if kind != "rtt_data":
            lines = self.flush() if kind == "rtt_state" else []
            if kind == "rtt_state" and event.get("state") in {"running", "searching", "stopped"}:
                self.ansi.clear()
            note = self.notes.note(event)
            if note:
                lines.append(Line(local_time(event["time"]), "", None, note))
            return lines
        direction, channel = event.get("direction", "up"), event["channel"]
        key = direction, channel
        time = local_time(event["received_at"])
        if event.get("binary"):
            lines = self.flush()
            lines.append(Line(time, direction, channel, event["text"]))
            return lines
        return self.text(key, time, direction, channel, event.get("text", ""), now)

    def text(
        self,
        key: tuple,
        time: datetime,
        direction: str,
        channel: int | None,
        text: str,
        now: float,
        column=None,
    ) -> list[Line]:
        """Add decoded text to the line of ``key``; CR is dropped, LF ends a line. Returns complete lines."""
        text = text.replace("\r", "")
        line = self.pending.setdefault(key, Line(time, direction, channel, last=now, column=column))
        line.last = now
        text = _CONTROL.sub(
            "", "".join(span[0] for span in self.ansi.setdefault(key, AnsiState()).feed(text))
        )
        lines = []
        for char in text:
            line = self.pending.setdefault(key, Line(time, direction, channel, last=now, column=column))
            if char == "\n":
                line = self.pending.pop(key)
                if line.text or key not in self._split_end:
                    lines.append(line)
                self._split_end.discard(key)
            else:
                self._split_end.discard(key)
                line.text += char
                if len(line.text) == MAX_LINE:
                    lines.append(self.pending.pop(key))
                    self._split_end.add(key)
        return lines
