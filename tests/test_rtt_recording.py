import base64
import json
import re
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from daplink_tools.backends.demo import DemoBackend
from daplink_tools.core.models import ConnectionConfig, OperationContext, ToolError
from daplink_tools.core.service import OperationService
from daplink_tools.rtt.config import RttConfig
from daplink_tools.rtt.recording import RotatingCapture
from daplink_tools.rtt.textlog import MAX_ESCAPE, MAX_LINE, AnsiState, TextLog

START = datetime(2026, 12, 14, 2, 30, 15, 102000, tzinfo=timezone.utc)


def packet(text, channel=0, direction="up", offset=0, raw=None, **extra):
    return {
        "event": "rtt_data",
        "stream_id": "test",
        "generation": 1,
        "direction": direction,
        "channel": channel,
        "text": text,
        "data_b64": base64.b64encode(text.encode() if raw is None else raw).decode(),
        "received_at": (START + timedelta(seconds=offset)).isoformat(timespec="milliseconds"),
        "monotonic": offset,
        **extra,
    }


def records(paths):
    return [
        json.loads(line)
        for path in paths
        if ".jsonl" in str(path)
        for line in Path(path).read_text(encoding="utf-8").splitlines()
    ]


@pytest.fixture
def session(tmp_path):
    backend = DemoBackend()
    backend.connect(ConnectionConfig(probe_id="DEMO-CMSIS-DAP-001", connect_mode="attach"))
    events = []
    service = OperationService(backend, events.append)
    now = [0.0]
    service.rtt.clock = lambda: now[0]

    def advance(seconds=0.1):
        now[0] += seconds
        service.rtt.poll()

    def start(**options):
        service.dispatch(
            "rtt_start", {"address": 0x20010000, "record_dir": str(tmp_path), **options}, OperationContext()
        )
        advance()
        advance()
        return service.rtt.status()

    yield service, events, start, advance
    service.rtt.shutdown()


def test_start_creates_both_files_with_headers_before_first_packet(session, tmp_path):
    service, events, _, _ = session
    status = service.rtt.start({"address": 0x20010000, "record_dir": str(tmp_path)})
    try:
        assert status["recording"] and status["record_keep"]
        assert status["record_text"] and status["record_raw"]
        assert Path(status["record_path"]).is_absolute()
        assert len(status["record_files"]) == 2
        for path in map(Path, status["record_files"]):
            assert re.fullmatch(r"rtt-\d{8}-\d{6}-[0-9a-f]{8}\.(log|jsonl)", path.name)
        raw = records(status["record_files"])
        assert raw[0]["event"] == "rtt_record_header" and raw[0]["version"] == 2
        assert raw[0]["connection"]["connect_mode"] == "attach"
        log = Path(status["record_files"][0]).read_bytes()
        assert log.startswith("# DAPLink Tools RTT 日志\n".encode())
        assert b"\r\n" not in log and not log.startswith(b"\xef\xbb\xbf")
        assert any(e["event"] == "rtt_record" and len(e["record_files"]) == 2 for e in events)
        assert status["record_bytes"] == sum(Path(p).stat().st_size for p in status["record_files"])
    finally:
        service.rtt.record({"keep": False})


@pytest.mark.parametrize("limit", [0, 2])
def test_volume_headers_numbering_and_optional_retention(tmp_path, limit):
    capture = RotatingCapture(str(tmp_path), "1a2b3c4d" * 4, 1024, limit, started_at=START, text=False)
    first = capture.files[0]
    try:
        for index in range(10):
            capture.write(packet("x" * 500 + "\n", sequence=index))
        capture.close()
        assert (first.exists()) == (limit == 0)
        assert len(capture.files) == (10 if limit == 0 else 2)
        assert any("-002.jsonl" in p.name for p in tmp_path.iterdir()) == (limit == 0)
        for path in capture.files:
            rows = records([path])
            assert rows[0]["event"] == "rtt_record_header"
            assert rows[0]["volume"] >= 1
        assert records(capture.files)[-1]["sequence"] == 9
    finally:
        capture.close()
        capture.release()


def test_same_name_never_overwrites_files_or_another_lease(tmp_path):
    first = RotatingCapture(str(tmp_path), "same-id", 4096, started_at=START)
    try:
        before = {p: p.read_bytes() for p in first.files}
        with pytest.raises(FileExistsError):
            RotatingCapture(str(tmp_path), "same-id", 4096, started_at=START)
        assert first._lease_path.exists()
        assert all(p.read_bytes() == data for p, data in before.items())
    finally:
        first.close()
        first.release()


def test_incremental_text_ansi_crlf_channels_and_first_byte_timestamp():
    log = TextLog()
    assert not log.feed(packet("", raw=b"\xe4", offset=0), 0)
    assert not log.feed(packet("\x1b[3", offset=0.1), 0.1)
    assert not log.feed(packet("1m中文", offset=0.2), 0.2)
    other = log.feed(packet("other\r\n", channel=1, offset=0.3), 0.3)
    assert [line.text for line in other] == ["other"]
    lines = log.feed(packet("日志\x1b[0m\r\n", offset=0.4), 0.4)
    assert [line.text for line in lines] == ["中文日志"]
    assert lines[0].time == START.astimezone()
    assert lines[0].format().endswith("   0   中文日志\n")
    assert "\x1b" not in lines[0].format()


def test_idle_flush_long_lines_and_directions_are_independent():
    log = TextLog()
    log.feed(packet("prompt>"), 0)
    assert not log.flush(idle_at=0.99)
    assert [line.text for line in log.flush(idle_at=1)] == ["prompt>"]
    lines = log.feed(packet("x" * (MAX_LINE + 3), offset=2), 2)
    assert [len(line.text) for line in lines] == [MAX_LINE]
    down = log.feed(packet("cmd\n", direction="down", offset=3), 3)
    assert down[0].direction == "down" and down[0].text == "cmd"
    assert " 0 › cmd" in down[0].format()
    assert [line.text for line in log.flush()] == ["xxx"]
    exact = TextLog().feed(packet("x" * MAX_LINE + "\n"), 0)
    assert len(exact) == 1


def test_real_split_utf8_idle_and_pause_flush_text_to_disk(session):
    service, _, start, advance = session
    start()
    raw = "中文".encode()
    service.backend._rtt_push(0, raw[:2])
    advance()
    service.backend._rtt_push(0, raw[2:] + b" prompt>")
    advance()
    path = next(Path(p) for p in service.rtt.status()["record_files"] if p.endswith(".log"))
    assert "中文 prompt>" not in path.read_text(encoding="utf-8")
    advance(1)
    assert "中文 prompt>" in path.read_text(encoding="utf-8")
    service.backend._rtt_push(0, b"before pause")
    advance()
    service.rtt.pause()
    assert "before pause" in path.read_text(encoding="utf-8")
    assert "已暂停采集" in path.read_text(encoding="utf-8")


def test_short_send_logs_only_written_bytes_and_no_up_sequence(session):
    service, events, start, _ = session
    start()
    sequence = service.rtt.sequence
    result = service.rtt.send({"text": "x" * 5000})
    assert result["written"] == 4095
    assert service.rtt.sequence == sequence
    raw = records(service.rtt.status()["record_files"])
    sent = [e for e in raw if e.get("direction") == "down"]
    assert len(sent) == 1 and "sequence" not in sent[0]
    assert base64.b64decode(sent[0]["data_b64"]) == b"x" * 4095
    assert not any(e.get("direction") == "down" for e in events)


def test_sent_binary_and_text_state_notes_and_raw_event_times(session):
    service, events, start, advance = session
    start()
    service.rtt.send({"text": "help\n"})
    advance()
    service.rtt.send({"data_b64": base64.b64encode(bytes(range(80))).decode()})
    service.rtt.stop()
    paths = service.rtt.status()["record_files"]
    log = next(Path(p) for p in paths if p.endswith(".log")).read_text(encoding="utf-8")
    assert " 0 › help\n" in log
    assert "HEX 00 01 02" in log and "3F …" in log and " 40 41" not in log
    assert "已找到控制块 0x20010000" in log and "采集已停止" in log
    raw = records(paths)
    for event in raw[1:]:
        if event["event"] != "rtt_data":
            assert datetime.fromisoformat(event["time"]).utcoffset() == timedelta(0)
    for event in events:
        if event["event"] != "rtt_data":
            assert "time" in event
    assert raw[-1]["event"] == "rtt_record" and not raw[-1]["recording"]


def test_keep_toggle_during_capture_and_save_after_disconnect(session):
    service, _, start, advance = session
    start(record_keep=False)
    first_paths = service.rtt.status()["record_files"]
    assert all(p.endswith(".part") for p in first_paths)
    saved = service.dispatch("rtt_record", {"keep": True}, OperationContext())
    assert all(not p.endswith(".part") for p in saved["record_files"])
    assert all(not Path(p).exists() for p in first_paths)
    service.rtt.record({"keep": False})
    service.backend._rtt_push(0, b"after toggle\n")
    advance()
    service.dispatch("disconnect", {}, OperationContext())
    status = service.dispatch("rtt_record", {"keep": True}, OperationContext())
    assert not status["connected"] and not status["recording"]
    log = next(Path(p) for p in status["record_files"] if p.endswith(".log")).read_text(encoding="utf-8")
    assert "Demo boot 1" in log and "after toggle" in log
    assert all(not p.endswith(".part") for p in status["record_files"])


def test_next_start_and_shutdown_remove_only_unkept_capture(session, tmp_path):
    service, events, start, _ = session
    start(record_keep=False)
    paths = list(service.rtt.status()["record_files"])
    service.rtt.stop()
    assert all(Path(p).exists() for p in paths)
    start(record_keep=True)
    assert all(not Path(p).exists() for p in paths)
    kept = list(service.rtt.status()["record_files"])
    service.rtt.stop()
    start(record_keep=False)
    temporary = list(service.rtt.status()["record_files"])
    service.rtt.shutdown()
    assert all(Path(p).exists() for p in kept)
    assert all(not Path(p).exists() for p in temporary)
    assert not list(tmp_path.glob("*.lock"))
    assert any(e["event"] == "rtt_record" and not e["record_files"] for e in events)


def test_stale_parts_are_cleaned_but_live_and_stopped_capture_are_protected(tmp_path):
    old = tmp_path / "rtt-abandoned.log.part"
    old.write_text("abandoned")
    user = tmp_path / "my.part"
    user.write_text("keep")
    live = RotatingCapture(str(tmp_path), "live-id", 4096, keep=False)
    try:
        live.close()
        result = subprocess.run(
            [
                sys.executable,
                "-c",
                "from daplink_tools.rtt.recording import RotatingCapture; import sys; RotatingCapture.clean_stale(sys.argv[1])",
                str(tmp_path),
            ],
            capture_output=True,
            timeout=10,
        )
        assert result.returncode == 0, result.stderr
        assert not old.exists() and user.exists()
        assert all(path.exists() for path in live.files)
    finally:
        live.cleanup()
        live.release()


def test_crash_orphans_cleaned_on_next_start(session, tmp_path):
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            "from daplink_tools.rtt.recording import RotatingCapture; import os,sys; "
            "c=RotatingCapture(sys.argv[1], 'deadbeef', 4096, keep=False); os._exit(0)",
            str(tmp_path),
        ],
        capture_output=True,
        timeout=10,
    )
    assert result.returncode == 0, result.stderr
    abandoned = list(tmp_path.glob("*.part"))
    assert len(abandoned) == 2
    session[2]()
    assert all(not path.exists() for path in abandoned)


def test_rename_failure_retries_continues_recording_and_retries_on_stop(session, monkeypatch):
    import daplink_tools.rtt.recording as recording

    service, events, start, advance = session
    start(record_keep=False)
    original = recording.os.replace
    attempts = []

    def fail(source, target):
        attempts.append(source)
        raise PermissionError("file busy")

    monkeypatch.setattr(recording.os, "replace", fail)
    status = service.rtt.record({"keep": True})
    assert len(attempts) == 6  # Three attempts for each format.
    assert status["recording"] and status["record_error"] and status["record_keep"]
    assert all(p.endswith(".part") for p in status["record_files"])
    service.backend._rtt_push(0, b"still writing\n")
    advance()
    assert any(e["event"] == "rtt_warning" for e in events)
    monkeypatch.setattr(recording.os, "replace", original)
    service.rtt.stop()
    final = service.rtt.status()
    assert not final["record_error"] and all(not p.endswith(".part") for p in final["record_files"])
    assert "still writing" in next(Path(p) for p in final["record_files"] if p.endswith(".log")).read_text(
        encoding="utf-8"
    )


def test_record_notifications_rotation_progress_and_state_unchanged(session):
    service, events, start, advance = session
    start(record_max_bytes=4096)
    state, reason = service.rtt.state, service.rtt.reason
    service.rtt.record({"keep": False})
    assert (service.rtt.state, service.rtt.reason) == (state, reason)
    assert events[-1]["event"] == "rtt_record"
    for _ in range(10):
        service.rtt._data(0, b"x" * 500, "x" * 500 + "\n")
    status = service.rtt.status()
    notice = next(e for e in reversed(events) if e["event"] == "rtt_record")
    assert notice["record_files"] == status["record_files"]
    assert status["record_bytes"] == sum(Path(p).stat().st_size for p in status["record_files"])
    count = sum(e["event"] == "rtt_record" for e in events)
    service.rtt._data(0, b"last", "last")
    advance(5)
    assert sum(e["event"] == "rtt_record" for e in events) > count
    service.rtt.stop()
    assert events[-1]["event"] == "rtt_record" and not events[-1]["recording"]


def test_low_space_on_start_and_during_capture_never_disconnects(session, monkeypatch):
    import daplink_tools.rtt.recording as recording

    service, events, start, _ = session
    free = [1 << 40]
    monkeypatch.setattr(recording.shutil, "disk_usage", lambda path: SimpleNamespace(free=free[0]))
    start(record_max_bytes=1024 * 1024 * 10)
    free[0] = 0
    for _ in range(270):
        service.rtt._data(0, b"x" * 4096, "x" * 4096)
    assert service.backend.connected and service.rtt.state == "running"
    assert not service.rtt.status()["recording"] and service.rtt.status()["record_error"]
    assert any(e["event"] == "rtt_warning" and "剩余空间" in e["message"] for e in events)
    service.rtt.stop()
    start()
    assert service.backend.connected and service.rtt.state == "running"
    assert not service.rtt.status()["recording"]


def test_no_space_check_if_disabled(session, monkeypatch):
    import daplink_tools.rtt.recording as recording

    monkeypatch.setattr(recording.shutil, "disk_usage", lambda path: pytest.fail("space check disabled"))
    session[2](record_min_free_bytes=0)
    assert session[0].rtt.status()["recording"]


@pytest.mark.parametrize(
    "params",
    [
        {"record_keep": 1},
        {"record_raw": "true"},
        {"record_text": None},
        {"record_raw": False, "record_text": False},
        {"record_max_files": -1},
        {"record_min_free_bytes": -1},
        {"record_min_free_bytes": True},
    ],
)
def test_invalid_record_config(params):
    with pytest.raises(ToolError):
        RttConfig.from_dict(params)


def test_no_directory_missing_files_and_invalid_keep_report_errors(session):
    service, _, _, _ = session
    service.rtt.start({"address": 0x20010000})
    with pytest.raises(ToolError, match="record_dir"):
        service.dispatch("rtt_record", {"keep": True}, OperationContext())
    for params in ({}, {"keep": 1}, {"keep": False, "extra": True}):
        with pytest.raises(ToolError):
            service.rtt.record(params)


def test_exclusive_creation_preserves_preexisting_text_file(tmp_path):
    name = f"rtt-{START.astimezone():%Y%m%d-%H%M%S}-12345678.log"
    path = tmp_path / name
    path.write_text("user data", encoding="utf-8")
    with pytest.raises(FileExistsError):
        RotatingCapture(str(tmp_path), "12345678", 4096, started_at=START)
    assert path.read_text(encoding="utf-8") == "user data"
    assert not list(tmp_path.glob("*.lock"))


def test_save_intent_survives_failed_rename_at_shutdown(session, monkeypatch, tmp_path):
    import daplink_tools.rtt.recording as recording

    service, _, start, _ = session
    start(record_keep=False)
    old = [Path(p) for p in service.rtt.status()["record_files"]]
    original = recording.os.replace

    def fail(*args):
        raise PermissionError("busy until exit")

    monkeypatch.setattr(recording.os, "replace", fail)
    service.rtt.record({"keep": True})
    service.rtt.shutdown()
    assert all(path.exists() for path in old)
    assert list(tmp_path.glob("*.lock"))
    monkeypatch.setattr(recording.os, "replace", original)
    start()
    for path in old:
        assert not path.exists()
        assert Path(str(path).removesuffix(".part")).exists()


def test_partial_rename_tracks_actual_paths_and_continues_both_formats(session, monkeypatch):
    import daplink_tools.rtt.recording as recording

    service, _, start, _ = session
    start(record_keep=False)
    original = recording.os.replace

    def rename(source, target):
        if str(source).endswith(".jsonl.part"):
            raise PermissionError("raw file busy")
        return original(source, target)

    monkeypatch.setattr(recording.os, "replace", rename)
    status = service.rtt.record({"keep": True})
    assert status["recording"] and status["record_error"]
    assert any(p.endswith(".log") for p in status["record_files"])
    assert any(p.endswith(".jsonl.part") for p in status["record_files"])
    service.rtt._data(0, b"mixed names\n", "mixed names\n")
    assert any("mixed names" in e.get("text", "") for e in records(status["record_files"]))
    log = next(Path(p) for p in status["record_files"] if p.endswith(".log"))
    assert "mixed names" in log.read_text(encoding="utf-8")
    monkeypatch.setattr(recording.os, "replace", original)
    service.rtt.stop()
    assert all(not p.endswith(".part") for p in service.rtt.status()["record_files"])


@pytest.mark.parametrize("text,raw", [(True, False), (False, True)])
def test_record_formats_can_be_selected_independently(session, text, raw):
    service, _, start, _ = session
    status = start(record_text=text, record_raw=raw)
    assert len(status["record_files"]) == 1
    assert status["record_files"][0].endswith(".log" if text else ".jsonl")
    assert status["recording"]


def test_record_maintenance_does_not_poll_target_when_paused(session, monkeypatch):
    service, events, start, advance = session
    start()
    service.rtt.pause()
    before = len([e for e in events if e["event"] == "rtt_record"])
    monkeypatch.setattr(service.backend, "read", lambda *args: pytest.fail("paused target accessed"))
    assert service.rtt.wait_timeout() is not None
    advance(5)
    assert len([e for e in events if e["event"] == "rtt_record"]) > before
    assert service.rtt.state == "paused"


def test_invalid_restart_preserves_previous_temporary_logs(session):
    service, _, start, _ = session
    start(record_keep=False)
    service.rtt.stop()
    before = service.rtt.status()
    with pytest.raises(ToolError):
        service.rtt.start({"address": 0x40000000})
    assert service.rtt.status()["record_files"] == before["record_files"]
    assert service.rtt.status()["config"] == before["config"]
    assert service.rtt.record({"keep": True})["record_keep"]


def test_disk_threshold_accepts_values_above_the_target_address_space():
    assert RttConfig.from_dict({"record_min_free_bytes": 8 << 30}).record_min_free_bytes == 8 << 30


def test_state_snapshot_after_record_failure_does_not_restore_stale_recording_flag(session, monkeypatch):
    service, events, start, _ = session
    start()

    def fail(*args):
        raise OSError("record unavailable")

    monkeypatch.setattr(service.rtt._record, "write", fail)
    service.rtt.pause()
    state = next(e for e in reversed(events) if e["event"] == "rtt_state")
    assert state["state"] == "paused" and not state["recording"] and state["record_error"]
    assert service.backend.connected


def test_metadata_events_are_preserved_verbatim_in_raw_record(session):
    service, events, start, _ = session
    start()
    service.rtt.record({"keep": False})
    service.rtt.record({"keep": True})
    service.rtt.pause()
    service.rtt.stop()
    raw = records(service.rtt.status()["record_files"])
    for event in events:
        if event["event"] in {"rtt_state", "rtt_channels", "rtt_record"}:
            assert event in raw


def test_long_split_ansi_strings_are_discarded_without_unbounded_carry():
    log = TextLog()
    assert not log.feed(packet("\x1b]0;" + "title" * 100), 0)
    lines = log.feed(packet("more title\x07visible\x1b7\x1b(B\n", offset=0.2), 0.2)
    assert [line.text for line in lines] == ["visible"]
    assert not log.feed(packet("\x1bPpayload"), 0.3)
    lines = log.feed(packet("\x1b\\after\n", offset=0.4), 0.4)
    assert [line.text for line in lines] == ["after"]


@pytest.mark.parametrize("escape", ["\x1b]", "\x1bP", "\x1b[", "\x1b^"])
def test_escape_length_limit_releases_parser_without_needing_a_newline(escape):
    ansi = AnsiState()
    spans = []
    for _ in range(MAX_ESCAPE // 32 + 2):
        spans.extend(ansi.feed((escape if not spans and not ansi._mode else "") + "1" * 32))
    spans.extend(ansi.feed("[INF] back\n"))
    text = "".join(span[0] for span in spans)
    assert "[INF] back" in text
    assert len(ansi._payload) <= MAX_ESCAPE and len(ansi._parameters) <= MAX_ESCAPE


def test_missing_stopped_record_file_is_reported_without_recreating_it(session):
    service, _, start, _ = session
    start()
    service.rtt.stop()
    path = Path(service.rtt.status()["record_files"][0])
    path.unlink()
    with pytest.raises(ToolError, match="清理"):
        service.rtt.record({"keep": False})
    assert not path.exists()


@pytest.mark.parametrize("escape", ["\x1b]", "\x1bP", "\x1b[31;", "\x1b"])
def test_unterminated_escape_recovers_at_newline_without_eating_later_logs(escape):
    log = TextLog()
    lines = []
    for index, text in enumerate(
        ("boot ok\n" + escape, "garbage\n", "[INF] sensor ready\n", "[ERR] overheat 85C\n")
    ):
        lines.extend(log.feed(packet(text, offset=index / 10), index / 10))
    lines.extend(log.flush())
    content = "\n".join(line.text for line in lines)
    assert "boot ok" in content
    assert "[INF] sensor ready" in content
    assert "[ERR] overheat 85C" in content


def test_unterminated_osc_preserves_live_text_log_and_raw_bytes(session):
    service, _, start, _ = session
    start()
    for text in ("boot ok\n\x1b]", "garbage\n", "[INF] sensor ready\n", "[ERR] overheat 85C\n"):
        service.rtt._data(0, text.encode(), text)
    service.rtt.stop()
    paths = [Path(p) for p in service.rtt.status()["record_files"]]
    text = next(p for p in paths if p.suffix == ".log").read_text(encoding="utf-8")
    assert "boot ok" in text and "[INF] sensor ready" in text and "[ERR] overheat 85C" in text
    up = [e for e in records(paths) if e["event"] == "rtt_data" and e["direction"] == "up"]
    assert b"[ERR] overheat 85C\n" in b"".join(base64.b64decode(e["data_b64"]) for e in up)


def test_blocked_old_temporary_file_warns_but_does_not_prevent_next_capture(session, monkeypatch):
    service, events, start, _ = session
    start(record_keep=False)
    service.rtt.stop()
    old = [Path(p) for p in service.rtt.status()["record_files"]]
    locked = old[0]
    original = Path.unlink

    def unlink(path, *args, **kwargs):
        if path == locked:
            raise PermissionError("file open in editor")
        return original(path, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", unlink)
    status = start()
    assert status["enabled"] and status["state"] == "running"
    assert locked.exists() and all(p not in old for p in map(Path, status["record_files"]))
    warnings = [e["message"] for e in events if e["event"] == "rtt_warning"]
    assert any(str(locked) in message and "继续" in message for message in warnings)


def test_failed_stop_rename_reports_final_result_and_actual_paths(session, monkeypatch):
    import daplink_tools.rtt.recording as recording

    service, events, start, _ = session
    start(record_keep=False)

    def fail(*args):
        raise PermissionError("file busy")

    monkeypatch.setattr(recording.os, "replace", fail)
    service.rtt.record({"keep": True})
    service.rtt.stop()
    warning = [e["message"] for e in events if e["event"] == "rtt_warning"][-1]
    assert "停止时" in warning and "仍失败" in warning
    assert "将在停止时重试" not in warning
    assert all(p in warning for p in service.rtt.status()["record_files"])


def test_failed_manual_rename_after_stop_does_not_promise_a_future_stop(session, monkeypatch):
    import daplink_tools.rtt.recording as recording

    service, events, start, _ = session
    start(record_keep=False)
    service.rtt.stop()

    def fail(*args):
        raise PermissionError("file busy")

    monkeypatch.setattr(recording.os, "replace", fail)
    service.rtt.record({"keep": True})
    warning = [e["message"] for e in events if e["event"] == "rtt_warning"][-1]
    assert "采集已停止" in warning and "将在停止时重试" not in warning


def test_public_text_header_matches_recorded_header_and_accepts_raw_metadata(session):
    from daplink_tools.rtt.textlog import format_text_header

    service, _, start, _ = session
    status = start()
    header = records(status["record_files"])[0]
    log = next(Path(p) for p in status["record_files"] if p.endswith(".log"))
    lines = log.read_text(encoding="utf-8").splitlines(keepends=True)
    assert format_text_header(header) == "".join(lines[:6])
    exported = format_text_header(header, from_raw=True)
    assert exported.startswith("# DAPLink Tools RTT 日志（由原始记录 .jsonl 生成）\n")
    assert f"# 采集 ID：{header['stream_id']}\n" in exported
    assert "（第 1 卷）" not in exported
    assert "未知" in format_text_header({"started_at": "invalid", "config": None, "connection": None})


@pytest.mark.parametrize("method,phase", [("write", "record_write"), ("idle", "record_flush")])
def test_record_formatter_bug_does_not_disconnect_or_crash_acquisition(session, monkeypatch, method, phase):
    service, events, start, advance = session
    start()

    def bad_format(*args):
        raise TypeError("formatter bug")

    monkeypatch.setattr(service.rtt._record, method, bad_format)
    service.backend._rtt_push(0, b"still receiving\n")
    advance()
    assert service.backend.connected and service.rtt.state == "running"
    status = service.rtt.status()
    assert not status["recording"] and "formatter bug" in status["record_error"]
    assert status["last_fault"]["category"] == "internal" and status["last_fault"]["phase"] == phase
    assert status["last_fault"]["memory_access"] is None
    assert any("still receiving" in event.get("text", "") for event in events)


@pytest.mark.parametrize("idle", [False, True])
def test_unterminated_ansi_tail_is_preserved_on_idle_or_stop(idle):
    log = TextLog()
    assert not log.feed(packet("prefix \x1b]prompt>"), 0)
    lines = log.flush(idle_at=1 if idle else None)
    assert [line.text for line in lines] == ["prefix prompt>"]


def test_recovered_ansi_tail_still_obeys_text_line_limit():
    log = TextLog()
    lines = log.feed(packet("x" * (MAX_LINE - 3) + "\x1b]" + "tail" * 20), 0)
    lines.extend(log.flush())
    assert all(len(line.text) <= MAX_LINE for line in lines)
    assert "".join(line.text for line in lines) == "x" * (MAX_LINE - 3) + "tail" * 20
