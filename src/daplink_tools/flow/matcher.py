"""Lines, reading positions and condition checks of a flow run (docs/flow-api.md#条件, #读取位置).

Lines follow the log-file rules of daplink_tools.rtt.textlog: ANSI sequences and control characters are
removed and a line holds at most MAX_LINE characters. RTT, and serial sources with ``newline: lf``, end a
line at LF only (CR is dropped); ``newline: any`` ends it at CR, LF or CRLF, a CRLF counting once even when
split between two chunks. Each RTT up channel and each serial source is a separate Stream.

The unfinished last line of a stream takes part in the checks and is checked again whenever it grows. A
Scan checks the lines of one ``wait`` or ``observe`` step in arrival order: for each line first the step's
own fail conditions (step source only), then the flow-level ones (every source), then the match, so a line
that satisfies both a fail condition and the match fails the step. The flow-level conditions see each line
(each length of an unfinished line) only once during the whole run.

Reading positions: ``program`` and ``reset`` end every unfinished line and move all positions to the end
(Matcher.to_end with ``cut``); a passed ``wait`` moves past the matched line (Matcher.consume); ``observe``
moves to the end when it ends, but leaves an unfinished line readable, so that a prompt printed during the
observation can still be waited for (Matcher.to_end without ``cut``).
"""

from __future__ import annotations

import itertools
import re
from collections import deque
from collections.abc import Iterator
from dataclasses import dataclass, field

from daplink_tools.rtt.textlog import _CONTROL, MAX_LINE, AnsiState

from .schema import MAX_GROUPS

TRANSCRIPT_LINES = 5000
TAIL_LINES = 20
# Unread text kept per stream. Beyond it the oldest unread lines are given up (the position moves past them).
RETAIN_CHARS = 4_000_000
_CONTROL_KEEP_CR = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1a\x1c-\x1f\x7f]")
_BREAKS = re.compile(r"\r\n|\r|\n")


def compact(spec: dict) -> dict:
    """A condition as written in reports: ``{"contains": …}`` or ``{"regex": …}``, ``ignore_case`` only if true."""
    result = {key: spec[key] for key in ("contains", "regex") if key in spec}
    if spec.get("ignore_case"):
        result["ignore_case"] = True
    return result


class Condition:
    """A validated ``contains`` or ``regex`` condition, compiled once."""

    def __init__(self, spec: dict):
        self.ignore_case = bool(spec.get("ignore_case", False))
        self._spec = compact(spec)
        if "regex" in spec:
            self.text = spec["regex"]
            self._regex = re.compile(self.text, re.IGNORECASE if self.ignore_case else 0)
        else:
            self.text = spec["contains"]
            self._regex = None
            self._needle = self.text.casefold() if self.ignore_case else self.text

    def search(self, line: str) -> list | None:
        """The groups of the first match (at most MAX_GROUPS; empty for ``contains``), or None."""
        if self._regex is not None:
            found = self._regex.search(line)
            return None if found is None else list(found.groups()[:MAX_GROUPS])
        haystack = line.casefold() if self.ignore_case else line
        return [] if self._needle in haystack else None

    def spec(self) -> dict:
        return dict(self._spec)


@dataclass(eq=False)
class Line:
    source: str
    channel: int | None
    index: int  # Position in its stream, counted from the first line of the run.
    text: str = ""
    time: float = 0.0  # Host monotonic time of the newest text (or of the line end).
    seq: int = 0  # Arrival order across all streams of the newest change.
    partial: bool = True  # Not ended by a newline: still growing, or cut by program, reset or the run end.
    closed: bool = False
    flow_checked: int = -1  # Text length last seen by the flow-level fail conditions.
    scan: int = 0  # The scan that last checked the line, and the length it saw.
    scan_checked: int = -1


@dataclass
class Hit:
    kind: str  # "match" or "fail"
    line: Line
    condition: Condition
    origin: str = ""  # Fail conditions: "step" or "flow".
    index: int = 0  # Position of the condition in its list.
    groups: list = field(default_factory=list)
    text: str = ""  # The line as it was checked.
    partial: bool = False
    time: float = 0.0


class Stream:
    """The lines of one RTT up channel or one serial source, with its reading position."""

    def __init__(
        self,
        source: str,
        channel: int | None,
        newline: str,
        sequence: Iterator[int],
        retain: int = RETAIN_CHARS,
    ):
        self.source, self.channel, self.newline = source, channel, newline
        self.lines: list[Line] = []  # Lines from index ``base`` on; older lines are dropped.
        self.base = 0
        self.position = 0  # Index of the first line not read yet.
        self.open: Line | None = None
        self.time = 0.0
        self._sequence = sequence
        self._retain = retain
        self._chars = 0
        self._ansi = AnsiState()
        self._after_cr = False
        self._split_end = False  # The last line was split at MAX_LINE: a newline right after ends nothing.

    @property
    def end(self) -> int:
        return self.base + len(self.lines)

    def at(self, index: int) -> Line:
        return self.lines[index - self.base]

    def unread(self) -> list[Line]:
        return [line for line in self.lines if line.index >= self.position]

    def feed(self, text: str, time: float) -> list[Line]:
        """Add decoded text; returns the lines it ended."""
        self.time = time
        text = "".join(span[0] for span in self._ansi.feed(text))
        if self.newline == "any":
            text = _CONTROL_KEEP_CR.sub("", text)
            if self._after_cr and text.startswith("\n"):
                text = text[1:]  # The LF of a CRLF split between two chunks.
                self._after_cr = False
            if text:
                self._after_cr = text.endswith("\r")
            parts = _BREAKS.split(text)
        else:
            parts = _CONTROL.sub("", text).split("\n")  # _CONTROL also removes CR.
        ended = []
        for number, part in enumerate(parts):
            if number:
                if self.open is not None:
                    ended.append(self._close(self.open, False, time))
                elif not self._split_end:
                    ended.append(self._close(self._start(time), False, time))
                self._split_end = False
            while part:
                self._split_end = False
                line = self.open or self._start(time)
                room = MAX_LINE - len(line.text)
                line.text += part[:room]
                self._chars += len(part[:room])
                part = part[room:]
                line.time, line.seq = time, next(self._sequence)
                if len(line.text) >= MAX_LINE:
                    ended.append(self._close(line, False, time))
                    self._split_end = True
        self._limit()
        return ended

    def cut(self) -> Line | None:
        """End the unfinished line without a newline; returns it when there was one."""
        tail = _CONTROL.sub("", self._ansi.finish().replace("\r", ""))
        self._after_cr = self._split_end = False
        if tail:
            line = self.open or self._start(self.time)
            room = MAX_LINE - len(line.text)
            line.text += tail[:room]
            self._chars += len(tail[:room])
        if self.open is None:
            return None
        return self._close(self.open, True, self.open.time)

    def consume(self, line: Line):
        self.position = max(self.position, line.index + 1)
        self._trim()

    def to_end(self, cut: bool) -> Line | None:
        ended = self.cut() if cut else None
        self.position = max(self.position, self.open.index if self.open is not None else self.end)
        self._trim()
        return ended

    def _start(self, time: float) -> Line:
        line = Line(self.source, self.channel, self.end, time=time, seq=next(self._sequence))
        self.lines.append(line)
        self.open = line
        return line

    def _close(self, line: Line, partial: bool, time: float) -> Line:
        line.partial, line.closed = partial, True
        line.time, line.seq = time, next(self._sequence)
        if self.open is line:
            self.open = None
        return line

    def _trim(self):
        drop = 0
        while (
            drop < len(self.lines)
            and self.lines[drop].index < self.position
            and self.lines[drop] is not self.open
        ):
            self._chars -= len(self.lines[drop].text)
            drop += 1
        if drop:
            del self.lines[:drop]
            self.base += drop

    def _limit(self):
        if self._chars <= self._retain:
            return
        drop = 0
        while self._chars > self._retain and drop < len(self.lines) and self.lines[drop] is not self.open:
            self._chars -= len(self.lines[drop].text)
            drop += 1
        if drop:
            self.position = max(self.position, self.lines[drop - 1].index + 1)
            del self.lines[:drop]
            self.base += drop


class Matcher:
    """All streams of a run, the flow-level check progress and the transcript (ended lines, capped)."""

    def __init__(
        self,
        newlines: dict | None = None,
        *,
        transcript_lines: int = TRANSCRIPT_LINES,
        retain_chars: int = RETAIN_CHARS,
    ):
        self.newlines = dict(newlines or {})  # Source name → "lf" or "any"; RTT and unknown sources use lf.
        self.streams: dict[tuple, Stream] = {}
        self.flow_cursor: dict[tuple, int] = {}
        self.transcript: deque[Line] = deque(maxlen=transcript_lines)
        self.dropped = 0
        self._retain = retain_chars
        self._sequence = itertools.count(1)
        self._scans = itertools.count(1)

    def stream(self, source: str, channel: int | None) -> Stream:
        key = (source, channel)
        stream = self.streams.get(key)
        if stream is None:
            newline = self.newlines.get(source, "lf")
            stream = self.streams[key] = Stream(source, channel, newline, self._sequence, self._retain)
        return stream

    def streams_of(self, source: str, channel: int | None = None) -> list[Stream]:
        """The streams of ``source``; with ``channel`` only that RTT channel."""
        return [
            stream
            for (name, number), stream in self.streams.items()
            if name == source and (channel is None or number == channel)
        ]

    def feed(self, source: str, channel: int | None, text: str, time: float) -> list[Line]:
        ended = self.stream(source, channel).feed(text, time)
        self._record(ended)
        return ended

    def to_end(self, cut: bool = True, source: str | None = None, channel: int | None = None):
        """Move reading positions to the end: all streams, or those of ``source`` (and ``channel``)."""
        streams = list(self.streams.values()) if source is None else self.streams_of(source, channel)
        for stream in streams:
            ended = stream.to_end(cut)
            if ended is not None:
                self._record([ended])

    def consume(self, line: Line):
        self.streams[(line.source, line.channel)].consume(line)

    def finish(self):
        """End every unfinished line (end of the run), so that the transcript has them as partial lines."""
        for stream in self.streams.values():
            ended = stream.cut()
            if ended is not None:
                self._record([ended])

    def unread(self, source: str, limit: int = TAIL_LINES) -> list[Line]:
        """The last ``limit`` lines of ``source`` after its reading positions, in arrival order."""
        lines = sorted((line for stream in self.streams_of(source) for line in stream.unread()), key=_seq)
        return lines[-limit:] if limit else lines

    def lines(self) -> list[Line]:
        """The transcript in time order."""
        return sorted(self.transcript, key=lambda line: (line.time, line.seq))

    def scan(self, source: str, channel: int | None, match: Condition | None, fail=(), flow_fail=()) -> Scan:
        return Scan(self, next(self._scans), source, channel, match, list(fail), list(flow_fail))

    def _record(self, lines: list[Line]):
        for line in lines:
            if self.transcript.maxlen is not None and len(self.transcript) == self.transcript.maxlen:
                self.dropped += 1
            self.transcript.append(line)


def _seq(line: Line) -> int:
    return line.seq


class Scan:
    """The checks of one ``wait`` (with ``match``) or ``observe`` (without) step."""

    def __init__(
        self,
        matcher: Matcher,
        number: int,
        source: str,
        channel: int | None,
        match: Condition | None,
        fail: list[Condition],
        flow_fail: list[Condition],
    ):
        self.matcher, self.number = matcher, number
        self.source, self.channel = source, channel
        self.match, self.fail, self.flow_fail = match, fail, flow_fail
        self.lines = 0  # Lines of the step's source (and channel) checked.
        self._cursor: dict[tuple, int] = {}

    def mine(self, key: tuple) -> bool:
        return key[0] == self.source and (self.channel is None or key[1] == self.channel)

    def check(self) -> Hit | None:
        """Check every line not checked yet at its current length, oldest change first; the first hit."""
        pending = []
        for key, stream in self.matcher.streams.items():
            floor, end = max(stream.position, stream.base), stream.end
            step_from = max(self._cursor.get(key, floor), floor) if self.mine(key) else end
            flow_from = max(self.matcher.flow_cursor.get(key, floor), floor) if self.flow_fail else end
            for index in range(min(step_from, flow_from), end):
                line = stream.at(index)
                size = len(line.text)
                step = index >= step_from and (line.scan != self.number or line.scan_checked < size)
                flow = index >= flow_from and line.flow_checked < size
                if step or flow:
                    pending.append((line.seq, line, step, flow))
        pending.sort(key=lambda item: item[0])
        hit = None
        for _, line, step, flow in pending:
            hit = self._evaluate(line, step, flow)
            if hit is not None:
                break
        self._advance()
        return hit

    def _evaluate(self, line: Line, step: bool, flow: bool) -> Hit | None:
        text = line.text
        if step:
            if line.scan != self.number:
                self.lines += 1
            line.scan, line.scan_checked = self.number, len(text)
            for index, condition in enumerate(self.fail):
                if condition.search(text) is not None:
                    return self._hit("fail", line, condition, "step", index)
        if flow:
            line.flow_checked = len(text)
            for index, condition in enumerate(self.flow_fail):
                if condition.search(text) is not None:
                    return self._hit("fail", line, condition, "flow", index)
        if step and self.match is not None:
            groups = self.match.search(text)
            if groups is not None:
                return self._hit("match", line, self.match, groups=groups)
        return None

    @staticmethod
    def _hit(
        kind: str, line: Line, condition: Condition, origin: str = "", index: int = 0, groups=None
    ) -> Hit:
        return Hit(
            kind, line, condition, origin, index, list(groups or []), line.text, line.partial, line.time
        )

    def _advance(self):
        """Skip ended lines that every check of this scan has seen in full."""
        for key, stream in self.matcher.streams.items():
            floor, end = max(stream.position, stream.base), stream.end
            if self.mine(key):
                cursor = max(self._cursor.get(key, floor), floor)
                while cursor < end and self._seen(stream.at(cursor)):
                    cursor += 1
                self._cursor[key] = cursor
            if self.flow_fail:
                cursor = max(self.matcher.flow_cursor.get(key, floor), floor)
                while (
                    cursor < end
                    and stream.at(cursor).closed
                    and stream.at(cursor).flow_checked == len(stream.at(cursor).text)
                ):
                    cursor += 1
                self.matcher.flow_cursor[key] = cursor

    def _seen(self, line: Line) -> bool:
        return line.closed and line.scan == self.number and line.scan_checked == len(line.text)
