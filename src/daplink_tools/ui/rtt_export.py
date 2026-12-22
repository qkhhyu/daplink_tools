"""The complete text log of one capture in a single file, for the terminal pages' "导出完整日志".

Qt-free, so the page can run it on a worker thread. The worker writes each RTT capture and each serial
port opening as text volumes (``.log``) and/or raw volumes (``.jsonl``), see ``rtt/recording.py``. The
text volumes are joined in order with the first volume's header; a capture recorded only as raw JSONL is
turned into the same text with ``rtt/textlog.py`` (``serialport/textlog.py`` for a serial port).
"""

from __future__ import annotations

import json
import os
import re
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import BinaryIO

from daplink_tools.rtt.textlog import Line, TextLog, format_text_header, local_time
from daplink_tools.serialport.textlog import SerialTextLog, format_serial_header

# rtt-<local start time>-<first 8 of the stream id>[-<volume>].<kind>[.part], see rtt-backend.md; a serial
# port's files start with serial-<port> (docs/serial-api.md#记录).
VOLUME = re.compile(r"^((?:rtt|serial-.+)-\d{8}-\d{6}-[0-9a-f]{8})(?:-(\d{3,}))?\.(log|jsonl)(?:\.part)?$")
SOURCES = {  # Header event: data event, state event and the text log that turns them into lines.
    "rtt_record_header": ("rtt_data", "rtt_state"),
    "serial_record_header": ("serial_data", "serial_state"),
}
TEXT_SUFFIXES = (".log", ".log.part")
RAW_SUFFIXES = (".jsonl", ".jsonl.part")


class ExportError(Exception):
    """A problem the operator can act on; the message says what."""


@dataclass(frozen=True)
class Exported:
    lines: int  # Log lines written; the header is not counted.
    source: str  # "log": joined text volumes; "jsonl": made from the raw volumes.
    volumes: int  # Volumes read.
    first: int  # Number of the first volume read: above 1 when older ones were rotated away.


def volume_number(path: str | Path) -> int:
    match = VOLUME.match(Path(path).name)
    return int(match.group(2)) if match and match.group(2) else 1


def export_name(files: Iterable[str]) -> str:
    """A file name for the export that never collides with the capture's own files."""
    for name in files:
        match = VOLUME.match(Path(name).name)
        if match:
            return f"{match.group(1)}-full.log"
    return f"rtt-{datetime.now():%Y%m%d-%H%M%S}-full.log"


def write_full_log(files: Iterable[str], target: str | Path, *, live: bool = False) -> Exported:
    """Write everything the capture's log files hold to ``target`` as one text log.

    ``files`` is the snapshot's ``record_files``. ``live`` says the capture is still writing them:
    a last line without its newline is then left out, as it is not finished yet.
    """
    paths = [Path(name) for name in files]
    target = Path(target)
    resolved = target.resolve()
    if any(path.resolve() == resolved for path in paths):
        raise ExportError("不能导出到本次采集自己的日志文件，请换一个文件名")
    text = [path for path in paths if path.name.endswith(TEXT_SUFFIXES)]
    raw = [path for path in paths if path.name.endswith(RAW_SUFFIXES)]
    chosen = text or raw
    if not chosen:
        raise ExportError("本次采集没有日志文件")
    missing = [str(path) for path in chosen if not path.is_file()]
    if missing:
        raise ExportError("日志文件已不存在（可能已被删除）：\n" + "\n".join(missing))
    temporary = target.with_name(f".{target.name}.export")
    try:
        with temporary.open("wb") as out:
            lines = _join_text(text, out, live) if text else _from_raw(raw, out)
        os.replace(temporary, target)
    except BaseException:
        temporary.unlink(missing_ok=True)
        raise
    return Exported(lines, "log" if text else "jsonl", len(chosen), volume_number(chosen[0]))


def _join_text(paths: list[Path], out: BinaryIO, live: bool) -> int:
    """Copy the text volumes in order: the first volume's header, then every log line."""
    count = 0
    for index, path in enumerate(paths):
        last = index == len(paths) - 1
        with path.open("rb") as source:
            header = True
            for line in source:
                if header and line.startswith(b"#"):
                    if index == 0:
                        out.write(line)
                    continue
                header = False
                if not line.endswith(b"\n"):
                    if live and last:
                        break  # The worker is writing this line right now.
                    line += b"\n"
                out.write(line)
                count += 1
    return count


def _from_raw(paths: list[Path], out: BinaryIO) -> int:
    """Turn the raw volumes into the text the worker writes to a ``.log``.

    The worker writes an unfinished line once its channel has been quiet for a second; replaying
    the events, the next event's time says whether that second had passed. Lines that cannot be
    read, such as one being written right now, are skipped.
    """
    log: TextLog = TextLog()
    data_event, state_event = SOURCES["rtt_record_header"]
    count = 0
    header = False
    offset: float | None = None  # Wall-clock seconds minus monotonic seconds, from data events.

    def write(lines: list[Line]) -> None:
        nonlocal count
        for line in lines:
            out.write(line.format().encode("utf-8"))
            count += 1

    for path in paths:
        with path.open("rb") as source:
            for raw in source:
                try:
                    event = json.loads(raw)
                except ValueError:
                    continue
                if not isinstance(event, dict) or not isinstance(event.get("event"), str):
                    continue
                kind = event["event"]
                if kind in SOURCES:
                    if not header:
                        out.write(raw_header(event).encode("utf-8"))
                        header = True
                        data_event, state_event = SOURCES[kind]
                        if kind == "serial_record_header":
                            config = event.get("config") if isinstance(event.get("config"), dict) else {}
                            log = SerialTextLog("any" if config.get("newline") == "any" else "lf")
                    continue
                if not _readable(event, data_event):
                    continue
                now = _monotonic(event, offset)
                if now is not None:
                    write(log.flush(idle_at=now))
                if kind == state_event:
                    write(log.flush())  # As feed() would; done here so a bad event loses nothing.
                try:
                    write(log.feed(event, 0.0 if now is None else now))
                except (KeyError, TypeError, ValueError, AttributeError, IndexError):
                    continue
                if kind == data_event and now is not None:
                    offset = _wall(event["received_at"]) - now
    write(log.flush())
    return count


def _readable(event: dict, data_event: str = "rtt_data") -> bool:
    try:
        if event["event"] == data_event:
            local_time(event["received_at"])
            channel = data_event != "rtt_data" or isinstance(event.get("channel"), int)
            return channel and isinstance(event.get("text", ""), str)
        local_time(event["time"])
        return True
    except (KeyError, TypeError, ValueError, AttributeError):
        return False


def _wall(value: str) -> float:
    return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()


def _monotonic(event: dict, offset: float | None) -> float | None:
    value = event.get("monotonic")
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return float(value)
    if offset is None:
        return None
    try:
        return _wall(event.get("time") or event.get("received_at")) - offset
    except (TypeError, ValueError, AttributeError):
        return None


def raw_header(event: dict) -> str:
    """Header lines like the worker's text log, from a raw volume's ``rtt_record_header`` or
    ``serial_record_header``."""
    if event.get("event") == "serial_record_header":
        return format_serial_header(event, from_raw=True)
    return format_text_header(event, from_raw=True)
