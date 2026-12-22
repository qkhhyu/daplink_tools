"""Text log of a serial port (docs/serial-api.md#记录): the RTT line rules without channel numbers."""

from __future__ import annotations

from daplink_tools.rtt.textlog import Line, TextLog, local_time, stamp

from .config import FLOW_NAMES, PARITY_LETTERS

RX_COLUMN = "     "
TX_COLUMN = "   › "


def settings_text(config: dict) -> str:
    """``115200 8N1`` from a config dictionary, as written in logs and titles."""
    try:
        text = (
            f"{config['baudrate']} {config['bytesize']}{PARITY_LETTERS[config['parity']]}{config['stopbits']}"
        )
    except (KeyError, TypeError):
        return ""
    flow = config.get("flow_control", "none")
    return text if flow == "none" else f"{text} · {FLOW_NAMES.get(flow, flow)}"


def format_serial_header(header: dict, *, from_raw: bool = False) -> str:
    """``#`` lines of a ``serial_record_header``: port, settings, start time and zone, volume."""
    config = header.get("config") if isinstance(header.get("config"), dict) else {}
    device = header.get("device") if isinstance(header.get("device"), dict) else {}
    try:
        started = local_time(str(header.get("started_at")))
        zone = started.strftime("%z")
        start = f"{stamp(started, date=True)} {zone[:3]}:{zone[3:]}"
    except (TypeError, ValueError, OverflowError):
        start = "未知"
    title = "# DAPLink Tools 串口日志" + ("（由原始记录 .jsonl 生成）" if from_raw else "")
    volume = header.get("volume")
    suffix = f"（第 {volume} 卷）" if not from_raw and type(volume) is int and volume > 0 else ""
    port = [str(header.get("port", ""))]
    if device.get("description"):
        port.append(str(device["description"]))
    if type(device.get("vid")) is int and type(device.get("pid")) is int:
        port.append(f"USB {device['vid']:04X}:{device['pid']:04X}")
    if device.get("serial_number"):
        port.append(f"序列号 {device['serial_number']}")
    newline = "CR、LF、CRLF" if config.get("newline") == "any" else "LF"
    return (
        f"{title}\n"
        f"# 采集 ID：{header.get('stream_id', '')}{suffix}\n"
        f"# 开始时间：{start}\n"
        f"# 端口：{' · '.join(port)}\n"
        f"# 设置：{settings_text(config) or '未知'} · 编码：{config.get('encoding', 'utf-8')} · 分行：{newline}\n"
        "# 时间为主机接收或写入时间（本地时区）；› 为发送，· 为提示\n"
    )


def state_note(event: dict) -> str:
    """The note line a ``serial_state`` or ``serial_warning`` event leaves in the text log."""
    if event.get("event") == "serial_warning":
        return str(event.get("message", ""))
    if event.get("event") != "serial_state":
        return ""
    state, reason, port = event.get("state"), event.get("reason"), event.get("port", "")
    error = event.get("error") or ""
    config = event.get("config") if isinstance(event.get("config"), dict) else {}
    if state == "open":
        if reason == "reopened":
            return f"已重新打开 {port}（第 {event.get('generation', 0)} 次打开）"
        if reason == "settings":
            return f"设置已修改：{settings_text(config)} · 编码 {config.get('encoding', '')}"
        return f"已打开 {port} · {settings_text(config)}"
    if state == "disconnected":
        if reason in ("unplugged", "io_error"):
            waiting = "，等待重新打开" if config.get("auto_reopen", True) else "；未开启自动重新打开"
            note = f"端口已断开：{port}{waiting}"
            return note if reason == "unplugged" else f"{note}（{error}）"
        return error
    if state == "error":
        return f"串口出错：{error}"
    if state == "closed":
        if reason == "flow":
            return "自动验证结束，端口已关闭"
        return "后端退出，端口已关闭" if reason == "worker_exit" else "端口已关闭"
    return ""


class SerialTextLog(TextLog):
    """Received and sent text in two columns; ``newline`` is ``lf`` (as RTT) or ``any`` (CR, LF, CRLF)."""

    def __init__(self, newline: str = "lf"):
        super().__init__()
        self.newline = newline
        self._after_cr: set[tuple] = set()

    def _lines_of(self, key: tuple, text: str) -> str:
        if self.newline != "any" or not text:
            return text
        after_cr = key in self._after_cr
        if text.endswith("\r"):
            self._after_cr.add(key)
        else:
            self._after_cr.discard(key)
        if after_cr and text.startswith("\n"):
            text = text[1:]  # The LF of a CRLF split between two reads.
        return text.replace("\r\n", "\n").replace("\r", "\n")

    def feed(self, event: dict, now: float) -> list[Line]:
        kind = event["event"]
        if kind != "serial_data":
            lines = self.flush() if kind == "serial_state" else []
            if kind == "serial_state":
                self.ansi.clear()
                self._after_cr.clear()
            note = state_note(event)
            if note:
                lines.append(Line(local_time(event["time"]), "", None, note))
            return lines
        direction = event.get("direction", "rx")
        key = (direction,)
        column = TX_COLUMN if direction == "tx" else RX_COLUMN
        time = local_time(event["received_at"])
        if event.get("binary"):
            lines = self.flush()
            lines.append(Line(time, direction, None, event.get("text", ""), column=column))
            return lines
        return self.text(key, time, direction, None, self._lines_of(key, event.get("text", "")), now, column)
