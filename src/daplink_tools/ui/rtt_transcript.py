"""Display model for RTT data: line assembly, terminal colours and filtering, without Qt.

An ``rtt_data`` event carries text decoded by the worker. It may hold half a line, several lines,
or nothing at all (a UTF-8 character split across packets arrives with the next packet). Lines are
assembled per up channel. A line still waiting for its newline is *open*: it grows in place while
nothing else has been printed after it, and otherwise continues on a new line. All times are host
receive times, never firmware timestamps.
"""

from __future__ import annotations

import re
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime

MAX_LINES = 10_000  # Display history; the JSONL record keeps everything.
MAX_LINE = 4_000  # A longer line is split, so one runaway line cannot stall the view.
MAX_PACKETS = 4_000
MAX_PACKET_BYTES = 1 << 20  # Raw bytes kept for the HEX view.
HEX_WIDTH = 16

_CSI = re.compile(r"\x1b\[([0-9;?]*)[ -/]*([@-~])")
_OSC = re.compile(r"\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)")
_PARTIAL = re.compile(r"\x1b(?:\[[0-9;?]*[ -/]*|\][^\x07\x1b]*)?\Z")  # \Z: not before a final newline.
_CONTROL = re.compile(r"[\x00-\x08\x0b-\x1a\x1c-\x1f\x7f]")  # Keeps tab, newline and ESC.
_LEVEL = re.compile(
    r"^\W{0,3}(?:\[[^\]]{1,40}\]\s*)?(?:"
    r"<(?P<tag>(?i:err|wrn|inf|dbg))>"
    r"|\[(?P<word>(?i:err|error|e|wrn|warn|warning|w|inf|info|i|dbg|debug|d))\]"
    r"|(?P<letter>[EWID])(?::|\s\(\d+\))"
    r"|(?P<upper>ERROR|WARNING|WARN|DEBUG|INFO)\b"
    r")"
)
_LEVEL_NAMES = {"e": "error", "w": "warning", "i": "info", "d": "debug"}

COLORS = {
    30: "black",
    31: "red",
    32: "green",
    33: "yellow",
    34: "blue",
    35: "magenta",
    36: "cyan",
    37: "white",
}
COLORS.update({code + 60: f"bright_{name}" for code, name in list(COLORS.items())})

Span = tuple[str, "str | None", bool]  # Text, colour key, bold.


def detect_level(text: str) -> str:
    """Level of a log line from common tags: Zephyr ``<err>``, ``[ERR]``, ``E:``, ``E (123)``."""
    match = _LEVEL.match(text[:80])
    if not match:
        return ""
    value = next(group for group in match.groups() if group)
    return _LEVEL_NAMES.get(value[0].lower(), "")


def stamp(time: datetime) -> str:
    return f"{time:%H:%M:%S}.{time.microsecond // 1000:03d}"


def hex_rows(data: bytes) -> list[str]:
    rows = []
    for offset in range(0, len(data), HEX_WIDTH):
        chunk = data[offset : offset + HEX_WIDTH]
        text = "".join(chr(byte) if 32 <= byte < 127 else "·" for byte in chunk)
        rows.append(f"{' '.join(f'{byte:02X}' for byte in chunk):<{HEX_WIDTH * 3 - 1}}  {text}")
    return rows


class AnsiState:
    """SGR colours for one channel. An escape sequence split across packets is carried over."""

    def __init__(self):
        self.color: str | None = None
        self.bold = False
        self._carry = ""

    def feed(self, text: str) -> list[Span]:
        text, self._carry = self._carry + text, ""
        if "\x1b" not in text:
            return [(text, self.color, self.bold)] if text else []
        text = _OSC.sub("", text)
        partial = _PARTIAL.search(text)
        if partial and len(text) - partial.start() <= 32:
            text, self._carry = text[: partial.start()], text[partial.start() :]
        spans: list[Span] = []
        position = 0
        for match in _CSI.finditer(text):
            if match.start() > position:
                spans.append((text[position : match.start()], self.color, self.bold))
            if match.group(2) == "m":
                self._sgr(match.group(1))
            position = match.end()  # Other sequences (cursor moves, erase line) are dropped.
        rest = text[position:].replace("\x1b", "")
        if rest:
            spans.append((rest, self.color, self.bold))
        return [span for span in spans if span[0]]

    def _sgr(self, parameters: str) -> None:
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
            elif code in (38, 48):  # 256-colour and RGB forms: skip their arguments.
                index += 2 if index + 1 < len(codes) and codes[index + 1] == 5 else 4
            index += 1


@dataclass
class Entry:
    """One display line: received (``rx``), sent from here (``tx``) or a tool note (``sys``)."""

    id: int
    kind: str
    time: datetime
    channel: int | None = None
    spans: list = field(default_factory=list)
    level: str = ""
    open: bool = False
    colored: bool = False

    @property
    def text(self) -> str:
        return "".join(span[0] for span in self.spans)


@dataclass
class Packet:
    id: int
    kind: str
    time: datetime
    channel: int | None
    data: bytes


class Transcript:
    """Bounded lines and raw packets. Clearing it never touches the worker's record."""

    def __init__(self, max_lines: int = MAX_LINES):
        self.max_lines = max_lines
        self.entries: deque[Entry] = deque()
        self.packets: deque[Packet] = deque()
        self._packet_bytes = 0
        self._open: dict[int, Entry] = {}
        self._ansi: dict[int, AnsiState] = {}
        self._next = 0

    def clear(self) -> None:
        """Clear the display. Half-received lines continue on a fresh line."""
        self.entries.clear()
        self.packets.clear()
        self._packet_bytes = 0
        self._open.clear()

    def reset_stream(self) -> None:
        """A new acquisition or a rebind: decoders and open lines do not carry over."""
        for entry in self._open.values():
            entry.open = False
        self._open.clear()
        self._ansi.clear()

    def _id(self) -> int:
        self._next += 1
        return self._next

    def _append(self, entry: Entry) -> Entry:
        self.entries.append(entry)
        while len(self.entries) > self.max_lines:
            old = self.entries.popleft()
            if old.open and self._open.get(old.channel) is old:
                del self._open[old.channel]
        return entry

    def _packet(self, kind: str, time: datetime, channel: int | None, data: bytes) -> None:
        if not data:
            return
        self.packets.append(Packet(self._id(), kind, time, channel, data))
        self._packet_bytes += len(data)
        while self.packets and (len(self.packets) > MAX_PACKETS or self._packet_bytes > MAX_PACKET_BYTES):
            self._packet_bytes -= len(self.packets.popleft().data)

    # --- input ---------------------------------------------------------------------------------

    def receive(self, channel: int, text: str, data: bytes, time: datetime) -> list[tuple[str, object]]:
        """Add one data event; returns view changes: ("append" | "update", Entry) and ("packet", Packet)."""
        changes: list[tuple[str, object]] = []
        self._packet("rx", time, channel, data)
        if data:
            changes.append(("packet", self.packets[-1]))
        text = _CONTROL.sub("", text.replace("\r\n", "\n").replace("\r", ""))
        for piece, color, bold in self._ansi.setdefault(channel, AnsiState()).feed(text):
            for index, part in enumerate(piece.split("\n")):
                if index:
                    self._close(channel, time, changes)
                while part:
                    room = MAX_LINE - len(self._open[channel].text) if channel in self._open else MAX_LINE
                    if room <= 0:
                        self._close(channel, time, changes)
                        continue
                    self._extend(channel, part[:room], color, bold, time, changes)
                    part = part[room:]
        return changes

    def _extend(self, channel, text, color, bold, time, changes) -> None:
        entry = self._open.get(channel)
        if entry is not None and (not self.entries or self.entries[-1] is not entry):
            entry.open = False  # Something else was printed after it; continue on a new line.
            del self._open[channel]
            entry = None
        if entry is None:
            entry = self._append(Entry(self._id(), "rx", time, channel, open=True))
            self._open[channel] = entry
            changes.append(("append", entry))
        elif not changes or changes[-1][1] is not entry:
            changes.append(("update", entry))
        if entry.spans and entry.spans[-1][1:] == (color, bold):
            entry.spans[-1] = (entry.spans[-1][0] + text, color, bold)
        else:
            entry.spans.append((text, color, bold))
        entry.colored = entry.colored or color is not None
        entry.level = "" if entry.colored else detect_level(entry.text)

    def _close(self, channel: int, time: datetime, changes) -> None:
        entry = self._open.pop(channel, None)
        if entry is not None:
            entry.open = False
        else:  # A newline with nothing before it: an empty line.
            changes.append(("append", self._append(Entry(self._id(), "rx", time, channel))))

    def sent(self, channel: int, text: str, data: bytes, time: datetime) -> list[tuple[str, object]]:
        entry = self._append(Entry(self._id(), "tx", time, channel, [(text, None, False)]))
        self._packet("tx", time, channel, data)
        changes: list[tuple[str, object]] = [("append", entry)]
        if data:
            changes.append(("packet", self.packets[-1]))
        return changes

    def note(self, text: str, level: str, time: datetime) -> list[tuple[str, object]]:
        entry = self._append(Entry(self._id(), "sys", time, None, [(text, None, False)], level))
        return [("append", entry)]

    # --- output --------------------------------------------------------------------------------

    @staticmethod
    def visible(entry: Entry | Packet, channel: int | None, needle: str) -> bool:
        """Channel views show that up channel, sends to the down channel with the same index and
        notes; a filter shows only matching lines."""
        if channel is not None and entry.channel is not None and entry.channel != channel:
            return False
        if needle:
            if isinstance(entry, Packet):
                return False
            return needle.casefold() in entry.text.casefold()
        return True

    def lines(
        self, channel: int | None = None, needle: str = "", timestamps: bool = True, channels: bool = True
    ) -> list[str]:
        """The visible text lines, laid out as the terminal shows them."""
        return [
            "".join(text for text, _ in prefix(entry, timestamps, channels)) + entry.text
            for entry in self.entries
            if self.visible(entry, channel, needle)
        ]

    def hex_lines(
        self, channel: int | None = None, timestamps: bool = True, channels: bool = True
    ) -> list[str]:
        result = []
        for packet in self.packets:
            if self.visible(packet, channel, ""):
                head = "".join(text for text, _ in prefix(packet, timestamps, channels))
                for index, row in enumerate(hex_rows(packet.data)):
                    result.append((head if index == 0 else " " * len(head)) + row)
        return result


def prefix(item: Entry | Packet, timestamps: bool, channels: bool) -> list[tuple[str, str]]:
    """Leading columns of a line as (text, style): receive time, channel and send marker.

    Styles are ``time``, ``muted``, ``tx`` and ``channel<N>``. With ``channels`` every line gets
    the same five-character column, so sent lines and notes stay aligned with received ones.
    """
    parts = [(stamp(item.time) + "  ", "time")] if timestamps else []
    if channels:
        if item.kind == "sys" or item.channel is None:
            parts.append((" ·   ", "muted"))
        else:
            parts.append((f"{item.channel:>2}", f"channel{item.channel}"))
            parts.append((" › " if item.kind == "tx" else "   ", "tx"))
    elif item.kind == "tx":
        parts.append(("› ", "tx"))
    return parts
