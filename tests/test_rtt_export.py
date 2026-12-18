"""The RTT page's complete-log export: text volumes joined, or the text rebuilt from raw JSONL."""

import base64
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from daplink_tools.rtt.recording import RotatingCapture
from daplink_tools.ui.rtt_export import ExportError, export_name, volume_number, write_full_log

START = datetime(2026, 12, 14, 2, 30, 15, 102000, tzinfo=timezone.utc)
STREAM = "1a2b3c4d" * 4
UP = [{"index": 0, "name": "Terminal"}, {"index": 1, "name": "Events"}]
DOWN = [{"index": 0, "name": "Terminal"}]


def at(offset: float) -> str:
    return (START + timedelta(seconds=offset)).isoformat(timespec="milliseconds")


def data(offset: float, text: str, channel: int = 0, direction: str = "up") -> dict:
    # In a real capture wall time and the monotonic clock advance together.
    return {
        "event": "rtt_data",
        "stream_id": STREAM,
        "generation": 1,
        "direction": direction,
        "channel": channel,
        "text": text,
        "data_b64": base64.b64encode(text.encode()).decode(),
        "received_at": at(offset),
        "monotonic": offset,
    }


def state(offset: float, name: str, reason: str = "", generation: int = 1) -> dict:
    return {
        "event": "rtt_state",
        "stream_id": STREAM,
        "state": name,
        "reason": reason,
        "error": "",
        "generation": generation,
        "address": 0x20010000,
        "up_channels": UP if name == "running" else [],
        "down_channels": DOWN if name == "running" else [],
        "config": {"auto_reconnect": True},
        "time": at(offset),
    }


def session(capture: RotatingCapture) -> None:
    """A short capture: partial lines, a prompt, a send, a warning, ANSI colour, pause and stop."""
    for event in (
        state(0.0, "searching", "start"),
        state(0.1, "running", "control_block_found"),
        data(0.2, "[INF] boot\n"),
        data(0.3, "evt 1\n", channel=1),
        data(0.4, "partial "),
        data(0.5, "line\n"),
        data(1.0, "prompt> "),
    ):
        capture.write(event)
    capture.idle(2.5)  # The worker polls: the prompt has waited a second, out it goes.
    for event in (
        data(3.0, "help\n", direction="down"),
        data(3.1, "[ECHO] help\n"),
        {"event": "rtt_warning", "stream_id": STREAM, "message": "RTT 日志告警示例", "time": at(3.2)},
        {"event": "rtt_record", "stream_id": STREAM, "record_bytes": 1, "time": at(3.25)},
        data(3.3, "\x1b[31mred\x1b[0m 中文\n"),
        data(3.4, "evt "),
        state(4.0, "paused", "user"),
        state(5.0, "running", "user", generation=2),
        data(5.1, "evt 2\n", channel=1),
        state(6.0, "stopped", "user", generation=2),
    ):
        capture.write(event)
    capture.close()


@pytest.fixture
def capture(tmp_path):
    made = []

    def make(**options) -> RotatingCapture:
        options = {"max_bytes": 1 << 20, "started_at": START, "min_free_bytes": 0, **options}
        result = RotatingCapture(str(tmp_path / "logs"), STREAM, **options)
        made.append(result)
        return result

    yield make
    for item in made:
        item.close()
        item.release()


def body(path: Path) -> list[str]:
    return [line for line in path.read_text(encoding="utf-8").splitlines() if not line.startswith("#")]


def test_text_volumes_are_copied_with_their_header(capture, tmp_path):
    log = capture()
    session(log)
    target = tmp_path / "full.log"
    result = write_full_log(map(str, log.files), target)
    assert (result.source, result.volumes, result.first) == ("log", 1, 1)
    assert target.read_bytes() == log.files[0].read_bytes()
    assert result.lines == len(body(target))
    lines = body(target)
    assert lines[0].endswith(" ·   已找到控制块 0x20010000 · 上行 0 Terminal、1 Events · 下行 0 Terminal")
    assert lines[1].endswith(" 0   [INF] boot") and lines[3].endswith(" 0   partial line")
    assert lines[4].endswith(" 0   prompt> ") and lines[5].endswith(" 0 › help")
    assert lines[-1].endswith(" ·   采集已停止")


def test_raw_volumes_give_the_same_text(capture, tmp_path):
    log = capture()
    session(log)
    text, raw = tmp_path / "text.log", tmp_path / "raw.log"
    write_full_log([str(log.files[0])], text)
    result = write_full_log([str(log.files[1])], raw)
    assert (result.source, result.volumes) == ("jsonl", 1)
    assert body(raw) == body(text) and result.lines == len(body(text))
    header = raw.read_text(encoding="utf-8").splitlines()[:6]
    assert header[0] == "# DAPLink Tools RTT 日志（由原始记录 .jsonl 生成）"
    assert header[1] == f"# 采集 ID：{STREAM}"
    assert header[2].startswith("# 开始时间：2026-12-14 ") and header[4].startswith("# 定位：自动扫描 RAM")


def test_many_volumes_are_joined_in_order(capture, tmp_path):
    log = capture(max_bytes=1024)
    log.write(state(0.0, "running", "control_block_found"))
    for index in range(60):
        log.write(data(0.1 + index / 100, f"line {index:02d} " + "x" * 40 + "\n", channel=index % 2))
    log.write(state(2.0, "stopped", "user"))
    log.close()
    text = [path for path in log.files if ".log" in path.name]
    raw = [path for path in log.files if ".jsonl" in path.name]
    assert len(text) > 3 and len(raw) > 3
    joined = tmp_path / "joined.log"
    result = write_full_log(map(str, log.files), joined)
    assert (result.source, result.volumes, result.first) == ("log", len(text), 1)
    content = joined.read_text(encoding="utf-8")
    assert content.count("# DAPLink Tools RTT 日志") == 1 and "（第 1 卷）" in content
    lines = body(joined)
    assert [line.split("line ")[1][:2] for line in lines if "line " in line] == [
        f"{n:02d}" for n in range(60)
    ]
    rebuilt = tmp_path / "rebuilt.log"
    write_full_log(map(str, raw), rebuilt)
    assert body(rebuilt) == lines


def test_volumes_rotated_away_are_reported(capture, tmp_path):
    log = capture(max_bytes=1024, max_files=2)
    for index in range(40):
        log.write(data(index / 10, f"line {index} " + "x" * 60 + "\n"))
    log.close()
    result = write_full_log(map(str, log.files), tmp_path / "full.log")
    text = [path for path in log.files if path.name.endswith(".log")]
    assert result.first > 2 and result.volumes == len(text) == 2
    assert volume_number(text[0]) == result.first


def test_a_line_being_written_is_left_out_while_capturing(tmp_path):
    volume = tmp_path / "rtt-20261214-103015-1a2b3c4d.log.part"
    volume.write_bytes("# 头\n2026-12-14 10:30:15.000   0   done\n2026-12-14 10:30:15.100   0   hal".encode())
    target = tmp_path / "full.log"
    assert write_full_log([str(volume)], target, live=True).lines == 1
    assert body(target) == ["2026-12-14 10:30:15.000   0   done"]
    assert write_full_log([str(volume)], target).lines == 2  # Stopped: it is all there is.
    assert target.read_text(encoding="utf-8").endswith("hal\n")


def test_unreadable_raw_lines_are_skipped(capture, tmp_path):
    log = capture(text=False)
    session(log)
    raw = log.files[0]
    good = tmp_path / "good.log"
    write_full_log([str(raw)], good)
    with raw.open("ab") as handle:
        handle.write(b'not json\n{"event": "rtt_data"}\n[1, 2]\n{"event": "rtt_state", "state": "running"}\n')
        handle.write(b'{"event": "rtt_data", "channel": 0, "received_at": "2026-12-14T02:31:00.000+00:00"')
    damaged = tmp_path / "damaged.log"
    write_full_log([str(raw)], damaged)
    assert body(damaged) == body(good)


def test_problems_are_explained(capture, tmp_path):
    log = capture()
    session(log)
    with pytest.raises(ExportError, match="自己的日志文件"):
        write_full_log(map(str, log.files), log.files[0])
    with pytest.raises(ExportError, match="没有日志文件"):
        write_full_log([], tmp_path / "full.log")
    log.files[0].unlink()
    with pytest.raises(ExportError, match="已不存在"):
        write_full_log(map(str, log.files), tmp_path / "full.log")
    assert not list(tmp_path.glob(".*.export"))  # No half-written file is left behind.


def test_export_names_never_collide_with_the_capture_files():
    assert export_name(["C:/logs/rtt-20261214-103015-1a2b3c4d-003.jsonl.part"]) == (
        "rtt-20261214-103015-1a2b3c4d-full.log"
    )
    assert (
        export_name(["C:/logs/rtt-20261214-103015-12345678.log"]) == "rtt-20261214-103015-12345678-full.log"
    )
    assert volume_number("rtt-20261214-103015-12345678.log") == 1
    assert volume_number("rtt-20261214-103015-12345678-012.log.part") == 12
    assert export_name(["other.txt"]).endswith("-full.log")


def test_unterminated_osc_does_not_hide_later_lines_in_full_log_export(capture, tmp_path):
    log = capture()
    for index, text in enumerate(
        ("boot ok\n\x1b]", "garbage\n", "[INF] sensor ready\n", "[ERR] overheat 85C\n")
    ):
        log.write(data(index / 10, text))
    log.close()
    exported = tmp_path / "recovered.log"
    write_full_log([str(p) for p in log.files if p.suffix == ".jsonl"], exported)
    text = exported.read_text(encoding="utf-8")
    assert "boot ok" in text and "[INF] sensor ready" in text and "[ERR] overheat 85C" in text
    assert body(exported) == body(next(p for p in log.files if p.suffix == ".log"))
