"""RTT terminal page on its own, and wired into the main window with the demo worker."""

import base64
import json
from pathlib import Path

import pytest
from PySide6.QtCore import QMimeData, QPoint, QPointF, QStandardPaths, Qt, QUrl
from PySide6.QtGui import QDragEnterEvent, QDropEvent, QShortcut, QWheelEvent

from daplink_tools.core.models import ToolError
from daplink_tools.settings import save_profile
from daplink_tools.ui import theme
from daplink_tools.ui.main_window import PAGES, MainWindow
from daplink_tools.ui.rtt_page import (
    FONT_DEFAULT,
    FONT_MAX,
    FONT_MIN,
    MAX_PENDING,
    MAX_SEND,
    ChannelTabs,
    HistoryEdit,
    RttPage,
    parse_hex,
)
from daplink_tools.ui.rtt_transcript import MAX_LINES

UP = [
    {"index": 0, "name": "Terminal", "size": 4096, "active": True},
    {"index": 1, "name": "Events", "size": 4096, "active": True},
]
DOWN = [{"index": 0, "name": "Terminal", "size": 4096, "active": True}]
RTT = PAGES.index("rtt")


def running(stream="s1", generation=1, **extra) -> dict:
    return {
        "stream_id": stream,
        "state": "running",
        "enabled": True,
        "reason": "control_block_found",
        "generation": generation,
        "address": 0x20010000,
        "up_channels": UP,
        "down_channels": DOWN,
        "config": {"encoding": "utf-8", "auto_reconnect": True},
        **extra,
    }


def data_event(channel: int, text: str, stream: str = "s1", raw: bytes | None = None) -> dict:
    raw = text.encode() if raw is None else raw
    return {
        "event": "rtt_data",
        "stream_id": stream,
        "channel": channel,
        "received_at": "2026-01-02T04:00:00.123+00:00",
        "data_b64": base64.b64encode(raw).decode("ascii"),
        "text": text,
    }


@pytest.fixture
def page(qtbot, qapp):
    QStandardPaths.setTestModeEnabled(True)
    # The look of the application, whatever an earlier test left: sizes depend on the stylesheet.
    qapp.setStyle("Fusion")
    theme.apply(qapp, theme.LIGHT)
    widget = RttPage()
    widget.resize(1400, 800)
    widget.show()
    qtbot.addWidget(widget)
    return widget


# --- page on its own ---------------------------------------------------------------------------


def test_old_default_record_folder_migrates_while_custom_folder_is_preserved(page, tmp_path):
    from daplink_tools.ui.rtt_page import _legacy_record_dir

    default = page.record_dir.text()
    page.apply_config({"record_dir": str(_legacy_record_dir())})
    assert page.record_dir.text() == default
    custom = str(tmp_path / "custom-logs")
    page.apply_config({"record_dir": custom})
    assert page.record_dir.text() == custom


@pytest.mark.parametrize(
    ("text", "data"),
    [
        ("01 02 A0 FF", b"\x01\x02\xa0\xff"),
        ("0102a0ff", b"\x01\x02\xa0\xff"),
        ("0x01, 0x02，0x03", b"\x01\x02\x03"),
        ("de-ad:be;ef", b"\xde\xad\xbe\xef"),
    ],
)
def test_hex_input_accepts_common_spellings(text, data):
    assert parse_hex(text) == data


@pytest.mark.parametrize("text", ["", "0x", "1", "0x1", "zz", "01 2"])
def test_hex_input_rejects_incomplete_bytes(text):
    with pytest.raises(ToolError):
        parse_hex(text)


def test_input_history_recalls_earlier_sends(qtbot):
    edit = HistoryEdit()
    qtbot.addWidget(edit)
    for text in ("one", "two", "two"):
        edit.remember(text)
    assert edit.history == ["one", "two"]
    edit.setText("draft")
    for key, expected in [
        (Qt.Key.Key_Up, "two"),
        (Qt.Key.Key_Up, "one"),
        (Qt.Key.Key_Up, "one"),
        (Qt.Key.Key_Down, "two"),
        (Qt.Key.Key_Down, "draft"),
    ]:
        qtbot.keyClick(edit, key)
        assert edit.text() == expected


def test_channel_tabs_only_offer_channels_being_captured(qtbot):
    tabs = ChannelTabs()
    qtbot.addWidget(tabs)
    chosen = []
    tabs.changed.connect(chosen.append)
    unused = {"index": 2, "name": "Unused", "size": 0, "active": False}
    tabs.set_channels([*UP, unused], captured={0})
    assert tabs.labels() == ["全部", "0 · Terminal", "1 · Events", "2 · Unused"]
    assert [tabs.group.button(i).isEnabled() for i in range(4)] == [True, True, False, False]
    tabs.select(1)  # Not captured this time: nothing to show.
    assert tabs.current() is None and chosen == []
    tabs.select(0)
    assert tabs.current() == 0 and chosen == [0]
    tabs.set_channels(UP)  # The list changed; the selection stays while it is still usable.
    assert tabs.current() == 0 and chosen == [0]
    tabs.set_channels([{"index": n, "name": f"C{n}", "size": 1024, "active": True} for n in range(5)])
    assert tabs.labels() == ["全部", "0", "1", "2", "3", "4"]  # Many channels: numbers only.


def test_output_is_shown_per_channel_and_filtered(page):
    page.set_snapshot(running())
    for channel, text in [(0, "[INF] boot\n"), (1, "[DBG] tick\n"), (0, "ready\n")]:
        page.handle_event(data_event(channel, text))
    page.flush()
    assert page.rx_bytes == len("[INF] boot\n[DBG] tick\nready\n")
    assert page.tabs.labels() == ["全部", "0 · Terminal", "1 · Events"]
    shown = page.terminal.toPlainText()
    assert "已找到控制块 0x20010000 · 上行 0 Terminal、1 Events · 下行 0 Terminal" in shown
    assert "[INF] boot" in shown and "[DBG] tick" in shown
    page.tabs.select(1)
    assert "[DBG] tick" in page.terminal.toPlainText()
    assert "[INF] boot" not in page.terminal.toPlainText()
    page.tabs.select(None)
    page.filter.setText("READY")
    page._apply_filter()
    lines = page.terminal.toPlainText().splitlines()
    assert len(lines) == 1 and lines[0].endswith(" 0   ready")


def test_export_contains_what_the_view_shows(page, tmp_path):
    page.set_snapshot(running())
    page.handle_event(data_event(0, "alpha\n"))
    page.handle_event(data_event(1, "beta\n"))
    page.tabs.select(0)
    page.time_button.setChecked(False)
    path = tmp_path / "view.log"
    assert page.export_to(str(path))
    exported = path.read_text(encoding="utf-8")
    assert exported.splitlines()[-1] == "alpha" and "beta" not in exported
    assert exported == page.visible_text() + "\n"
    assert page.banner.title.text() == "已导出当前视图"
    assert not page.export_to(str(tmp_path / "missing" / "view.log"))
    assert page.banner.title.text() == "导出失败"


def test_freezing_the_view_keeps_receiving_and_counts_new_lines(page):
    page.set_snapshot(running())
    page.handle_event(data_event(0, "one\n"))
    page.flush()
    before = page.terminal.toPlainText()
    page.freeze_button.setChecked(True)
    page.handle_event(data_event(0, "two\n"))
    page.handle_event(data_event(1, "three\n"))
    page.flush()
    assert page.terminal.toPlainText() == before
    assert page.terminal.hold.text() == "显示已暂停 · 新增 2 行 · 点击继续"
    assert page.rx_bytes == len("one\ntwo\nthree\n")
    page.terminal.hold.click()
    assert not page.freeze_button.isChecked() and page.terminal.hold.isHidden()
    assert "three" in page.terminal.toPlainText()


def test_hex_view_shows_raw_bytes_and_sets_the_filter_aside(page):
    page.set_snapshot(running())
    page.handle_event(data_event(0, "AB\n"))
    page.filter.setText("zzz")
    page._apply_filter()
    assert "AB" not in page.terminal.toPlainText()
    page.hex_button.setChecked(True)
    assert not page.filter.isEnabled() and "不按文字过滤" in page.filter.toolTip()
    assert "41 42 0A" in page.terminal.toPlainText() and "AB·" in page.terminal.toPlainText()
    assert "41 42 0A" in page.visible_text()
    page.hex_button.setChecked(False)
    assert page.filter.isEnabled() and "AB" not in page.terminal.toPlainText()


def test_display_history_is_bounded(page):
    page.set_snapshot(running())
    page.handle_event(data_event(0, "".join(f"line {n}\n" for n in range(MAX_LINES + 50))))
    page.flush()
    assert page.terminal.line_count() == MAX_LINES == len(page.transcript.entries)
    assert page.terminal.toPlainText().splitlines()[-1].endswith(f"line {MAX_LINES + 49}")


def test_sending_checks_the_input_before_queueing(page):
    sent = []
    page.send_requested.connect(lambda channel, data: sent.append((channel, bytes(data))))
    assert not page.send_button.isEnabled()  # Only while capture is running.
    page.set_snapshot(running(config={"encoding": "gb18030", "auto_reconnect": True}))
    assert page.send_button.isEnabled() and page.down.currentData() == 0
    page.input.setText("你好")
    page._send()
    assert sent == [(0, "你好\n".encode("gb18030"))]
    assert page.input.text() == "" and page.input.history == ["你好"]
    page.send_mode.setCurrentIndex(1)
    page.input.setText("0x01, 0x02 a0ff")
    page._send()
    assert sent[-1] == (0, b"\x01\x02\xa0\xff")
    page.input.setText("0x1")
    assert page.input.property("invalid")
    page._send()
    assert len(sent) == 2 and page.banner.title.text() == "无法发送"
    page.send_mode.setCurrentIndex(0)
    page.input.setText("x" * MAX_SEND)
    page._send()  # With the line ending it is one byte too many.
    assert len(sent) == 2 and "最多发送" in page.banner.body.text()
    page.set_pending(MAX_PENDING - 2)
    page.input.setText("abc")
    page._send()
    assert len(sent) == 2 and "1 MiB" in page.banner.body.text()
    page.flush()
    shown = page.terminal.toPlainText()
    assert " 0 › 你好" in shown and " 0 › HEX 01 02 A0 FF" in shown


def test_waiting_bytes_are_shown_only_when_they_wait(qtbot, page):
    page.set_pending(10)
    assert page.pending_label.isHidden()  # Most writes finish at once.
    qtbot.waitUntil(lambda: not page.pending_label.isHidden(), timeout=2000)
    assert page.pending_label.text() == "待写入 10 B" and not page.cancel_send.isHidden()
    page.set_pending(0)
    assert page.pending_label.isHidden() and page.cancel_send.isHidden()


def test_state_changes_leave_notes_and_banners(page):
    page.set_snapshot(running())
    # A flash pauses capture for its check and again for the write: one note for the operation.
    page.set_snapshot(running(state="paused", reason="operation"))
    page.set_snapshot(running(state="searching", reason="operation_complete"))
    page.set_snapshot(running(state="paused", reason="operation"))
    page.set_snapshot(running(generation=2))
    shown = page.visible_text()
    assert shown.count("前台操作进行中，暂停采集") == 1
    assert "已重新找到控制块 0x20010000（第 2 次定位）" in shown
    assert page.state_detail.full_text().endswith("第 2 次定位")

    page.set_snapshot(running(generation=2, state="paused", reason="operation_failed"))
    assert page.state_title.text() == "采集已暂停"
    assert not page.banner.isHidden() and page.banner.title.text() == "采集保持暂停"
    page.set_actions(start=False, stop=True, pause=True, resume=True)
    assert page.pause_button.text() == "恢复采集"
    resumed = []
    page.resume_requested.connect(lambda: resumed.append(True))
    page.pause_button.click()
    assert resumed
    page.set_snapshot(running(generation=3))
    assert page.banner.isHidden()  # The state's banner goes once capture runs again.

    error = running(generation=3, state="error", reason="search_timeout", error="10 秒内未找到")
    page.set_snapshot(error)
    assert page.banner.title.text() == "未找到 RTT 控制块"
    page.show_banner("success", "已导出显示内容")  # The operator's own message stays.
    page.set_snapshot(running(generation=4))
    assert not page.banner.isHidden() and page.banner.title.text() == "已导出显示内容"

    page.worker_stopped()
    assert page.state_title.text() == "已停止"
    assert "后端已停止，采集已结束" in page.visible_text()
    assert page.locate.isEnabled() and page.poll.isEnabled() and page.lock_note.isHidden()


def test_settings_are_locked_while_capturing(page):
    assert page.locate.isEnabled() and page.lock_note.isHidden()
    page.set_snapshot(running())
    assert not page.locate.isEnabled() and not page.encoding.isEnabled()
    assert not page.lock_note.isHidden()


def record_snapshot(tmp_path, *, keep=True, recording=True, **extra) -> dict:
    """A capture in view whose two log files are in tmp_path/logs."""
    folder = tmp_path / "logs"
    suffix = "" if keep else ".part"
    files = [str(folder / f"rtt-20261214-103015-abcdef01.{kind}{suffix}") for kind in ("log", "jsonl")]
    values = {
        "record_path": str(folder),
        "record_files": files,
        "record_keep": keep,
        "recording": recording,
        "record_bytes": 12 * 1024,
        "record_error": "",
    }
    return running(stream="abcdef0123456789", **{**values, **extra})


def test_log_indicator_and_status_follow_the_files(page, tmp_path):
    folder = str(tmp_path / "logs")
    page.set_snapshot(record_snapshot(tmp_path))
    assert page.record_button.isVisible() and page.record_button.text() == "记录中 · 12.0 KiB"
    assert page.record_status.text() == "正在写入 · 12.0 KiB · 保存"
    assert page.record_where.full_text() == folder and page.record_problem.isHidden()
    assert "rtt-20261214-103015-abcdef01.log" in page.record_button.toolTip()
    assert page.export_full_action.isEnabled()
    stopped = {"state": "stopped", "enabled": False, "reason": "user", "recording": False}
    page.set_snapshot(record_snapshot(tmp_path, keep=False, **stopped))
    assert page.record_button.isVisible() and page.record_button.text() == "日志 · 12.0 KiB"
    assert page.record_status.text() == "上次采集 · 12.0 KiB · 未保存：下次开始采集或退出程序时删除"
    page.set_snapshot(record_snapshot(tmp_path, recording=False, record_error="磁盘已满"))
    assert page.record_button.text() == "记录已停止 · 12.0 KiB"
    assert page.record_problem.text() == "记录出错：磁盘已满"
    page.set_snapshot(record_snapshot(tmp_path, record_error="文件被占用"))  # Still writing: a rename failed.
    assert page.record_button.text() == "记录中 · 12.0 KiB"
    assert page.record_problem.text() == "保存状态未能更新，停止采集时重试：文件被占用"
    page.set_snapshot(record_snapshot(tmp_path, record_files=[], recording=False, record_error="空间不足"))
    assert page.record_button.text() == "记录已停止" and page.record_problem.text() == "记录出错：空间不足"
    assert page.record_status.isHidden() and page.record_where.isHidden()
    page.set_snapshot(running(stream="s2"))  # A capture without log files.
    assert page.record_button.isHidden() and page.record_status.isHidden() and page.record_problem.isHidden()
    assert not page.export_full_action.isEnabled()


def settings_fit(page) -> bool:
    """No row of the settings panel is cut off: its body is no wider than the visible part."""
    area = page.settings_area
    return area.widget().width() <= area.viewport().width()


def test_a_long_log_path_does_not_widen_the_settings_panel(qtbot, page):
    page.resize(1400, 600)  # Short enough for the vertical scroll bar.
    area = page.settings_area
    body = area.widget()
    qtbot.waitUntil(lambda: area.verticalScrollBar().isVisible())
    before = body.minimumSizeHint().width(), page.settings_panel.width()
    assert settings_fit(page)  # Its rows fit beside the scroll bar, so nothing is cut off on the right.
    folder = "C:\\" + "\\".join(f"very-long-folder-name-{n}" for n in range(8))
    page.set_snapshot(
        {
            "stream_id": "s1",
            "state": "stopped",
            "enabled": False,
            "record_path": folder,
            "record_files": [f"{folder}\\rtt-20261214-103015-abcdef01.log"],
            "record_error": f"[WinError 32] 文件被占用: '{folder}\\rtt-20261214-103015-abcdef01.log.part'",
        }
    )
    qtbot.wait(50)
    assert (body.minimumSizeHint().width(), page.settings_panel.width()) == before and settings_fit(page)
    assert page.record_where.full_text() == folder and page.record_where.toolTip() == folder
    assert page.record_problem.isVisible() and "very-long-folder-name-7" in page.record_problem.text()


def test_a_wider_font_widens_the_settings_panel_instead_of_cutting_rows_off(qtbot, page):
    page.resize(1400, 600)
    narrowest = page.settings_panel.width()
    qtbot.waitUntil(lambda: settings_fit(page))
    page.setStyleSheet("QWidget { font-size: 18px; }")  # Wider glyphs, as in a fallback font.
    qtbot.waitUntil(lambda: page.settings_panel.width() > narrowest)
    qtbot.waitUntil(lambda: page.settings_area.verticalScrollBar().isVisible() and settings_fit(page))
    page.setStyleSheet("")
    qtbot.waitUntil(lambda: page.settings_panel.width() == narrowest)


def test_keep_switch_before_starting_decides_for_the_next_capture(page):
    requests = []
    page.keep_requested.connect(requests.append)
    assert page.keep_button.isChecked() and page.keep_button.isEnabled()
    assert page.start_params()["record_keep"] is True
    page.keep_button.click()
    assert not page.keep_button.isChecked() and requests == []  # No files to rename yet.
    params = page.start_params()
    assert params["record_keep"] is False and params["record_text"] and params["record_raw"]
    assert page.config_data()["record_keep"] is False
    page.record_text.setChecked(False)
    page.record_raw.setChecked(False)  # No log files at all.
    assert "record_dir" not in page.start_params() and "record_keep" not in page.start_params()
    assert not page.keep_button.isEnabled() and not page.record_dir.isEnabled()


def test_keep_switch_on_a_capture_with_files_asks_the_worker(page, tmp_path):
    requests = []
    page.keep_requested.connect(requests.append)
    page.set_keep_allowed(True)
    page.set_snapshot(record_snapshot(tmp_path))
    assert page.keep_button.isChecked() and page.keep_button.isEnabled()
    page.keep_button.click()
    assert requests == [False] and not page.keep_button.isEnabled()  # Until the worker answers.
    page.set_snapshot(record_snapshot(tmp_path, keep=False))  # Its rtt_record event.
    page.keep_done()
    assert not page.keep_button.isChecked() and page.keep_button.isEnabled()
    assert page.start_params()["record_keep"] is False  # The next capture follows the switch.
    page.keep_button.click()
    page.keep_done()  # The request failed: the switch shows what the files are.
    assert requests == [False, True] and not page.keep_button.isChecked()
    page.set_keep_allowed(False)  # Another command is running.
    assert not page.keep_button.isEnabled()
    page.set_keep_allowed(True)
    page.set_snapshot(running(stream="s2"))  # Capturing without log files: nothing to keep.
    assert not page.keep_button.isEnabled()


def test_capture_settings_roundtrip(qtbot, page, tmp_path):
    page.locate.setCurrentIndex(1)
    page.address.setText("0x20010000")
    page.all_channels.setChecked(False)
    page.channels.setText("0, 1，1")
    page.poll.setText("50")
    page.timeout.setText("3")
    page.encoding.setCurrentText("gb18030")
    page.reconnect.setChecked(False)
    page.record_raw.setChecked(False)
    page.record_dir.setText(str(tmp_path / "logs"))
    page.record_mb.setText("2")
    page.record_files.setText("3")
    page.record_free.setText("100")
    page.keep_button.click()
    assert page.start_params() == {
        "address": 0x20010000,
        "up_channels": [0, 1],
        "poll_interval_ms": 50,
        "search_timeout_ms": 3000,
        "encoding": "gb18030",
        "auto_reconnect": False,
        "record_dir": str(tmp_path / "logs"),
        "record_keep": False,
        "record_text": True,
        "record_raw": False,
        "record_max_bytes": 2 * 1024 * 1024,
        "record_max_files": 3,
        "record_min_free_bytes": 100 * 1024 * 1024,
    }
    other = RttPage()
    qtbot.addWidget(other)
    other.apply_config(page.config_data())
    assert other.config_data() == page.config_data()
    assert other.start_params() == page.start_params()
    assert not other.keep_button.isChecked()


def test_settings_of_the_wrong_type_are_ignored(page):
    before = page.config_data()
    page.apply_config(None)
    page.apply_config(["not", "a", "dict"])
    page.apply_config(
        {
            "locate": "nowhere",
            "poll_ms": 5,
            "record_text": "yes",
            "record_keep": 1,
            "record_dir": "",
            "record_free_mb": 512,
            "encoding": 7,
        }
    )
    assert page.config_data() == before


def test_profiles_from_before_log_files_get_the_new_defaults(page, tmp_path):
    folder = str(tmp_path / "old-logs")
    page.apply_config({"record": False, "record_dir": folder, "record_mb": "20", "record_files": "5"})
    data = page.config_data()
    assert data["record_text"] and data["record_raw"] and data["record_keep"]
    assert data["record_dir"] == folder and data["record_mb"] == "20"
    assert data["record_files"] == "0"  # It meant "delete all but the last 5 volumes"; now 0 is never.
    assert page.start_params()["record_max_files"] == 0


@pytest.mark.parametrize(
    ("setup", "message"),
    [
        (lambda p: (p.locate.setCurrentIndex(1), p.address.setText("0x20010002")), "4 字节对齐"),
        (lambda p: (p.locate.setCurrentIndex(1), p.address.setText("")), "控制块地址"),
        (lambda p: p.locate.setCurrentIndex(2), "ELF"),
        (lambda p: (p.locate.setCurrentIndex(2), p.elf.setText("Z:/missing/app.elf")), "找不到 ELF"),
        (lambda p: p.scan_start.setText("0x20000000"), "同时填写"),
        (lambda p: (p.all_channels.setChecked(False), p.channels.setText("16")), "0 到 15"),
        (lambda p: p.poll.setText("1"), "轮询间隔"),
        (lambda p: p.timeout.setText("301"), "查找超时"),
        (lambda p: p.encoding.setCurrentText("no-such-codec"), "未知的文本编码"),
        (lambda p: p.record_dir.setText(""), "日志目录"),
        (lambda p: p.record_mb.setText("0"), "每卷大小"),
        (lambda p: p.record_files.setText("101"), "保留卷数"),
        (lambda p: p.record_free.setText("-1"), "最低剩余空间"),
    ],
)
def test_invalid_capture_settings_are_explained(page, setup, message):
    setup(page)
    with pytest.raises(ToolError, match=message):
        page.start_params()


def test_program_page_elf_can_be_used_for_the_symbol(page):
    page.set_program_file("C:/fw/app.hex")
    assert page.use_program.isHidden()
    page.set_program_file("C:/fw/app.elf")
    page.locate.setCurrentIndex(2)
    assert not page.use_program.isHidden()
    page.use_program.click()
    assert page.elf.text() == "C:/fw/app.elf"


def test_view_preferences_roundtrip(qtbot, page):
    page.settings_button.setChecked(False)
    page.time_button.setChecked(False)
    page.send_mode.setCurrentIndex(1)
    page.ending.setCurrentIndex(page.ending.findText("CR"))
    page.input.remember("help")
    page.input.remember("status")
    page.set_font_size(15)
    data = page.view_data()
    other = RttPage()
    qtbot.addWidget(other)
    other.apply_view(data)
    assert other.view_data() == data
    assert other.settings_panel.isHidden() and not other.terminal.timestamps
    assert other.terminal.font_size == 15
    other.apply_view({"settings": "no", "history": [1, "", "ok"], "line_ending": "??", "font_size": True})
    assert other.input.history == ["ok"] and other.ending.currentText() == "CR"
    assert other.terminal.font_size == 15
    other.apply_view({"font_size": 99})  # Hand-edited settings: kept within range.
    assert other.terminal.font_size == FONT_MAX


def center_row(widget, header) -> int:
    return widget.mapTo(header, widget.rect().center()).y()


def test_title_state_and_actions_share_one_row(page):
    header = page.header_bar
    for widget in (
        page.state_title,
        page.state_detail,
        page.counters,
        page.keep_button,
        page.start_button,
        page.window_button,
    ):
        assert header.isAncestorOf(widget)
        assert abs(center_row(widget, header) - center_row(page.mode_switch, header)) <= 2
    # The "RTT / 串口" switch names the page in the main window and carries its description.
    assert page.title.isHidden() and page.mode_switch.isVisible()
    assert page.subtitle.isHidden() and "采集在后台进行" in page.mode_switch.toolTip()


def test_a_narrow_page_keeps_state_and_actions_in_the_row(qtbot, page, tmp_path):
    page.set_snapshot(record_snapshot(tmp_path))
    page.set_target(True, "HALTED")  # The longest row: logging, and the target needs resuming.
    page.set_actions(start=True, stop=True, pause=True, resume=True)
    assert page.header_level == 0 and page.mode_switch.isVisible() and page.counters.isVisible()
    assert page.keep_button.text() == "保存日志" and page.record_button.text() == "记录中 · 12.0 KiB"
    levels = []
    # The title goes first, then the counters, then labels. Where each goes depends on the font.
    for width in (1400, 1250, 1100, 900, 760):
        page.resize(width, 800)
        qtbot.wait(50)
        levels.append(page.header_level)
        assert page._header_width() <= page._header_room(), width
        for widget in (page.state_title, page.record_button, page.target_button, page.keep_button):
            assert widget.isVisible(), (width, widget)
    assert levels == sorted(levels) and levels[0] == 0 and levels[-1] == 3
    assert page.mode_switch.isVisible() and page.counters.isHidden()
    assert page.settings_button.text() == "" and page.keep_button.text() == ""
    assert page.pause_button.text() == "" and page.stop_button.text() == ""
    assert page.pause_button.accessibleName() == "暂停采集" and "暂停采集" in page.pause_button.toolTip()
    assert page.target_button.text() == "继续运行" and page.record_button.text() == "12.0 KiB"
    page.resize(1400, 800)
    qtbot.waitUntil(lambda: page.header_level == 0)
    assert page.mode_switch.isVisible() and page.counters.isVisible()
    assert page.pause_button.text() == "暂停采集" and page.stop_button.text() == "停止"
    assert page.target_button.text() == "目标已暂停 · 继续运行"
    assert page.keep_button.text() == "保存日志" and page.record_button.text() == "记录中 · 12.0 KiB"


def wheel(widget, delta: int, modifiers=Qt.KeyboardModifier.ControlModifier) -> None:
    widget.wheelEvent(
        QWheelEvent(
            QPointF(20, 20),
            QPointF(20, 20),
            QPoint(0, 0),
            QPoint(0, delta),
            Qt.MouseButton.NoButton,
            modifiers,
            Qt.ScrollPhase.NoScrollPhase,
            False,
        )
    )


def test_text_size_follows_ctrl_wheel_the_menu_and_the_keys(page):
    terminal = page.terminal
    assert terminal.font_size == FONT_DEFAULT and not page.zoom_reset_action.isEnabled()
    wheel(terminal, 120)
    assert terminal.font_size == FONT_DEFAULT + 1 and terminal.font().pixelSize() == FONT_DEFAULT + 1
    wheel(terminal, 60)  # A touchpad's small steps add up.
    assert terminal.font_size == FONT_DEFAULT + 1
    wheel(terminal, 60)
    assert terminal.font_size == FONT_DEFAULT + 2
    wheel(terminal, -120, Qt.KeyboardModifier.NoModifier)  # Plain wheel scrolls.
    assert terminal.font_size == FONT_DEFAULT + 2
    page.zoom_out_action.trigger()
    assert terminal.font_size == FONT_DEFAULT + 1 and page.zoom_reset_action.isEnabled()
    page.zoom_reset_action.trigger()
    assert terminal.font_size == FONT_DEFAULT
    page.set_font_size(100)
    assert terminal.font_size == FONT_MAX and not page.zoom_in_action.isEnabled()
    page.zoom(-100)
    assert terminal.font_size == FONT_MIN and not page.zoom_out_action.isEnabled()
    assert terminal.font().pixelSize() == FONT_MIN
    keys = {shortcut.key().toString() for shortcut in page.findChildren(QShortcut)}
    assert {"Ctrl+=", "Ctrl++", "Ctrl+-", "Ctrl+0", "Ctrl+F"} <= keys


def test_settings_panel_folds_away_in_a_narrow_window(qtbot, page):
    qtbot.waitUntil(lambda: not page.settings_panel.isHidden())
    page.resize(900, 800)
    qtbot.waitUntil(lambda: page.settings_panel.isHidden())
    assert not page.settings_button.isChecked() and page.view_data()["settings"]  # Choice kept.
    page.resize(1400, 800)
    qtbot.waitUntil(lambda: not page.settings_panel.isHidden())
    page.settings_button.click()  # The operator closes it: it stays closed when wide again.
    page.resize(900, 800)
    page.resize(1400, 800)
    qtbot.wait(50)
    assert page.settings_panel.isHidden() and not page.view_data()["settings"]


# --- in the main window, with the demo worker ----------------------------------------------------


def idle(window) -> bool:
    return window.client.ready and not window.client.busy and window._flow is None


@pytest.fixture
def window(qtbot, qapp, tmp_path):
    QStandardPaths.setTestModeEnabled(True)
    qapp.setStyle("Fusion")
    widget = MainWindow(demo=True, settings_path=str(tmp_path / "settings.local.json"))
    widget.show()
    qtbot.addWidget(widget)
    qtbot.waitUntil(lambda: idle(widget) and widget.connection.probe_count() == 2, timeout=15000)
    yield widget
    qtbot.waitUntil(lambda: not widget.client.busy and widget._flow is None, timeout=10000)
    widget.close()


def click(qtbot, widget):
    qtbot.mouseClick(widget, Qt.MouseButton.LeftButton)


def log(window) -> str:
    return window.console.toPlainText()


def wait_running(qtbot, window, after: int = 0) -> None:
    snapshot = lambda: window.rtt.snapshot  # noqa: E731
    qtbot.waitUntil(
        lambda: (
            idle(window) and snapshot().get("state") == "running" and snapshot().get("generation", 0) > after
        ),
        timeout=15000,
    )


def start_capture(qtbot, window) -> None:
    window._navigate(RTT)
    click(qtbot, window.rtt.start_button)
    wait_running(qtbot, window)
    qtbot.waitUntil(lambda: "Demo boot" in window.rtt.visible_text(), timeout=5000)


def choose(qtbot, window, path) -> None:
    window._choose_firmware(str(path))
    qtbot.waitUntil(lambda: window._image is not None, timeout=5000)


def test_capture_attaches_without_reset_and_shows_firmware_output(qtbot, window):
    connection = window.connection
    connection.mode.setCurrentIndex(connection.mode.findData("halt"))
    window._navigate(RTT)
    rtt = window.rtt
    assert rtt.start_button.isEnabled() and not window.connected
    assert rtt.stop_button.isHidden() and window.rtt_pill.isHidden()
    start_capture(qtbot, window)
    assert window.connected and window._device.get("state") == "RUNNING"
    assert "RTT 采集以附加方式连接" in log(window)
    assert connection.raw_config()["connect_mode"] == "halt"  # The saved choice is untouched.
    assert rtt.tabs.labels() == ["全部", "0 · Terminal", "1 · Events"]
    assert rtt.down.currentText() == "0 · Terminal" and rtt.send_button.isEnabled()
    assert rtt.start_button.isHidden() and rtt.stop_button.isEnabled()
    assert not window.rtt_pill.isHidden() and window.rtt_pill.text() == "RTT 接收中"
    qtbot.waitUntil(lambda: "[DBG] heartbeat" in rtt.visible_text(), timeout=5000)
    window._navigate(0)
    click(qtbot, window.rtt_pill)  # The status bar leads back to the terminal.
    assert window._current_page() == "rtt"


def test_text_and_hex_sends_are_echoed_by_the_firmware(qtbot, window):
    start_capture(qtbot, window)
    rtt = window.rtt
    rtt.input.setText("版本 你好")
    qtbot.keyClick(rtt.input, Qt.Key.Key_Return)
    qtbot.waitUntil(lambda: "[ECHO] 版本 你好" in rtt.visible_text(), timeout=5000)
    rtt.send_mode.setCurrentIndex(1)
    rtt.input.setText("41 42 43 0A")
    click(qtbot, rtt.send_button)
    qtbot.waitUntil(lambda: "[ECHO] ABC" in rtt.visible_text(), timeout=5000)
    shown = rtt.visible_text()
    assert " 0 › 版本 你好" in shown and " 0 › HEX 41 42 43 0A" in shown
    assert rtt.tx_bytes == len("版本 你好\n".encode()) + 4
    assert rtt.input.history == ["版本 你好", "41 42 43 0A"]
    assert "rtt_send" not in log(window)  # Sends stay out of the operation log.


def test_a_large_send_is_written_as_the_firmware_reads_it(qtbot, window):
    start_capture(qtbot, window)
    rtt = window.rtt
    rtt.input.setText("x" * 6000)  # More than the 4 KiB down buffer holds.
    rtt._send()
    qtbot.waitUntil(lambda: rtt.tx_bytes == 6001 and not window._sends, timeout=10000)
    assert rtt.pending_label.isHidden()
    assert "[ECHO] xxxx" in rtt.visible_text()


def test_bytes_wait_for_a_halted_target_and_can_be_cancelled(qtbot, window):
    start_capture(qtbot, window)
    rtt = window.rtt
    generation = rtt.snapshot["generation"]
    window._control("halt", "rtt")
    wait_running(qtbot, window, generation)
    assert not rtt.target_button.isHidden() and rtt.target_button.isEnabled()
    rtt.input.setText("y" * 6000)
    rtt._send()
    qtbot.waitUntil(lambda: not rtt.pending_label.isHidden(), timeout=5000)
    assert rtt.pending_label.text().startswith("待写入 1.9 KiB")
    click(qtbot, rtt.cancel_send)
    assert rtt.pending_label.isHidden() and not window._sends
    qtbot.waitUntil(lambda: "已取消发送，放弃" in rtt.visible_text(), timeout=2000)
    click(qtbot, rtt.target_button)  # The firmware runs again.
    qtbot.waitUntil(lambda: idle(window) and rtt.target_button.isHidden(), timeout=10000)
    assert window._device.get("state") == "RUNNING"


def test_pause_resume_stop_and_a_new_capture(qtbot, window):
    start_capture(qtbot, window)
    rtt = window.rtt
    first = rtt.snapshot["stream_id"]
    click(qtbot, rtt.pause_button)
    qtbot.waitUntil(lambda: idle(window) and rtt.snapshot.get("state") == "paused", timeout=5000)
    assert rtt.pause_button.text() == "恢复采集" and not rtt.send_button.isEnabled()
    assert window.rtt_pill.text() == "RTT 已暂停"
    click(qtbot, rtt.pause_button)
    wait_running(qtbot, window, 1)
    click(qtbot, rtt.stop_button)
    qtbot.waitUntil(lambda: idle(window) and not rtt.snapshot.get("enabled"), timeout=5000)
    assert rtt.state_title.text() == "已停止" and window.rtt_pill.isHidden()
    assert rtt.locate.isEnabled() and rtt.lock_note.isHidden()
    assert rtt.tabs.labels() == ["全部", "0 · Terminal", "1 · Events"]  # Earlier output stays sortable.
    click(qtbot, rtt.start_button)
    wait_running(qtbot, window)
    assert rtt.snapshot["stream_id"] != first
    assert rtt.visible_text().count("开始采集 · 自动扫描 RAM") == 2


def test_flashing_from_the_terminal_shows_the_new_firmware_start(qtbot, window, tmp_path):
    start_capture(qtbot, window)
    rtt = window.rtt
    boots = rtt.visible_text().count("Demo boot")
    generation = rtt.snapshot["generation"]
    firmware = tmp_path / "app.bin"
    firmware.write_bytes(bytes(range(64)))
    choose(qtbot, window, firmware)
    window._flash_shortcut()  # F5
    wait_running(qtbot, window, generation)
    assert window._current_page() == "rtt"  # F5 keeps the terminal in view.
    assert window.program.result.level == "success"
    qtbot.waitUntil(lambda: rtt.visible_text().count("Demo boot") > boots, timeout=5000)
    assert "前台操作进行中，暂停采集" in rtt.visible_text()


def test_a_failed_operation_keeps_capture_paused_until_resumed(qtbot, window, tmp_path):
    start_capture(qtbot, window)
    rtt = window.rtt
    bad = tmp_path / "bad.bin"
    bad.write_bytes(b"\x01\x02\x03\x04")
    choose(qtbot, window, bad)
    window.program.base.setText("0x40000000")
    qtbot.waitUntil(lambda: window._image is not None and window.program.program_button.isEnabled())
    window._flash_shortcut()
    qtbot.waitUntil(lambda: idle(window) and rtt.snapshot.get("reason") == "operation_failed", timeout=10000)
    assert rtt.banner.title.text() == "采集保持暂停"
    assert "0x40000000" in rtt.visible_text().splitlines()[-1]  # Why, next to the log it interrupted.
    assert rtt.pause_button.text() == "恢复采集" and rtt.pause_button.isEnabled()
    assert window.rtt_pill.text() == "RTT 已暂停"
    click(qtbot, rtt.pause_button)
    wait_running(qtbot, window, 1)
    assert rtt.banner.isHidden()


def record_paths(window) -> list[Path]:
    return [Path(name) for name in window.rtt.snapshot.get("record_files") or []]


def test_log_files_are_written_from_the_start_and_can_be_dropped_or_kept(qtbot, window, rtt_log_dir):
    rtt = window.rtt
    start_capture(qtbot, window)
    files = record_paths(window)
    assert [path.suffix for path in files] == [".log", ".jsonl"]  # Text and raw, from the start.
    assert all(path.parent == rtt_log_dir and path.is_file() for path in files)
    assert rtt.record_button.isVisible() and rtt.record_button.text().startswith("记录中 · ")
    assert rtt.keep_button.isChecked() and rtt.keep_button.isEnabled()
    assert "Demo boot" in files[0].read_text(encoding="utf-8")  # Readable while it is written.
    assert f"日志写入 {rtt_log_dir}" in log(window)
    click(qtbot, rtt.keep_button)  # Do not keep: the worker gives the files a .part suffix.
    qtbot.waitUntil(lambda: idle(window) and rtt.snapshot.get("record_keep") is False, timeout=5000)
    temporary = record_paths(window)
    assert all(path.name.endswith(".part") and path.is_file() for path in temporary)
    assert not any(path.exists() for path in files)
    assert not rtt.keep_button.isChecked() and rtt.keep_button.isEnabled()
    assert "RTT 日志改为不保存" in log(window)
    click(qtbot, rtt.stop_button)
    qtbot.waitUntil(lambda: idle(window) and not rtt.snapshot.get("enabled"), timeout=5000)
    assert "未保存：下次开始采集或退出程序时删除" in rtt.record_status.text()
    assert rtt.record_button.text().startswith("日志 · ") and rtt.keep_button.isEnabled()
    click(qtbot, rtt.keep_button)  # Changed one's mind after stopping: keep it all after all.
    qtbot.waitUntil(lambda: idle(window) and rtt.snapshot.get("record_keep") is True, timeout=5000)
    assert record_paths(window) == files and all(path.is_file() for path in files)
    assert "已保存" in rtt.record_status.text()
    text = files[0].read_text(encoding="utf-8")
    assert text.startswith("# DAPLink Tools RTT 日志") and text.rstrip().endswith("采集已停止")
    records = [json.loads(line) for line in files[1].read_text(encoding="utf-8").splitlines()]
    assert records[0]["event"] == "rtt_record_header"
    assert {record["stream_id"] for record in records} == {rtt.snapshot["stream_id"]}


def test_logs_that_are_not_kept_go_when_the_next_capture_starts(qtbot, window):
    rtt = window.rtt
    window._navigate(RTT)
    click(qtbot, rtt.keep_button)  # Decided before starting.
    start_capture(qtbot, window)
    first = record_paths(window)
    assert first and all(path.name.endswith(".part") for path in first)
    assert not rtt.keep_button.isChecked()
    click(qtbot, rtt.stop_button)
    qtbot.waitUntil(lambda: idle(window) and not rtt.snapshot.get("enabled"), timeout=5000)
    assert all(path.is_file() for path in first)  # Until the next start, it can still be kept.
    click(qtbot, rtt.start_button)
    wait_running(qtbot, window)
    assert not any(path.exists() for path in first)
    assert all(path.name.endswith(".part") for path in record_paths(window))


def test_the_complete_log_can_be_exported_while_capturing(qtbot, window, tmp_path):
    rtt = window.rtt
    start_capture(qtbot, window)
    rtt.input.setText("help")
    qtbot.keyClick(rtt.input, Qt.Key.Key_Return)
    qtbot.waitUntil(lambda: "[ECHO] help" in rtt.visible_text(), timeout=5000)
    rtt.clear_view()  # The view is empty now; the log is not.
    assert rtt.export_full_action.isEnabled()
    target = tmp_path / "exported" / "full.log"
    target.parent.mkdir()
    assert rtt.export_full_to(str(target))
    qtbot.waitUntil(lambda: rtt.banner.title.text() in ("已导出完整日志", "导出完整日志失败"), timeout=5000)
    assert rtt.banner.title.text() == "已导出完整日志", rtt.banner.text()
    assert "采集仍在进行" in rtt.banner.body.text() and rtt.export_full_action.isEnabled()
    text = target.read_text(encoding="utf-8")
    assert text.startswith("# DAPLink Tools RTT 日志")
    assert "Demo boot" in text and " 0 › help" in text and "[ECHO] help" in text


def test_record_events_show_the_size_and_older_ones_are_ignored(qtbot, window):
    start_capture(qtbot, window)
    rtt = window.rtt
    update = {**rtt.snapshot, "event": "rtt_record", "record_bytes": 5 * 1024 * 1024}
    window._rtt_event(update)
    assert rtt.record_button.text() == "记录中 · 5.0 MiB"
    window._rtt_event({**update, "stream_id": "an-older-capture", "record_bytes": 1})
    assert rtt.record_button.text() == "记录中 · 5.0 MiB"
    assert rtt.state_title.text() == "接收中"  # Record events never change the capture state.


def test_worker_exit_ends_capture_and_capture_can_start_again(qtbot, window):
    start_capture(qtbot, window)
    rtt = window.rtt
    window.client.process.kill()  # Demo backend only.
    qtbot.waitUntil(lambda: not window.client.ready, timeout=10000)
    assert rtt.state_title.text() == "已停止" and window.rtt_pill.isHidden()
    assert "后端已停止，采集已结束" in rtt.visible_text()
    assert not rtt.start_button.isEnabled()
    click(qtbot, window.restart_button)
    qtbot.waitUntil(lambda: idle(window) and window.connection.probe_count() == 2, timeout=15000)
    click(qtbot, rtt.start_button)
    wait_running(qtbot, window)


def test_events_of_an_ended_capture_are_ignored_and_gaps_are_reported(qtbot, window):
    start_capture(qtbot, window)
    rtt = window.rtt
    stream = rtt.snapshot["stream_id"]
    received = rtt.rx_bytes
    window._rtt_event(data_event(0, "ghost\n", stream="an-older-capture"))
    gap = {"event": "rtt_gap", "stream_id": stream, "dropped_events": 3, "dropped_bytes": 2048}
    window._rtt_event(gap)
    shown = rtt.visible_text()
    assert "ghost" not in shown
    assert "跳过 3 包（约 2.0 KiB）；记录文件不受影响" in shown
    assert rtt.rx_bytes >= received + 2048


def test_a_lost_probe_shows_in_the_connection_bar_until_reconnected(qtbot, window):
    start_capture(qtbot, window)
    rtt = window.rtt
    stream = rtt.snapshot["stream_id"]
    device = dict(window._device)
    lost = {**rtt.snapshot, "event": "rtt_state", "state": "disconnected", "reason": "transport_lost"}
    window._rtt_event({**lost, "error": "USB 传输失败"})
    window._rtt_event({"event": "rtt_connection", "stream_id": stream, "connected": False})
    assert not window.connected
    assert window.connection.state.full_text() == "连接中断 · RTT 等待重连"
    assert rtt.state_title.text() == "连接中断" and window.rtt_pill.text() == "RTT 等待重连"
    assert "探针连接中断：USB 传输失败；每秒尝试重连同一探针" in rtt.visible_text()
    assert not rtt.send_button.isEnabled()
    window._rtt_event({"event": "rtt_connection", "stream_id": stream, "connected": True, "device": device})
    assert window.connected and "RTT 已重新连接同一探针" in log(window)


def test_a_flow_command_waits_for_an_rtt_write_in_flight(qtbot, window):
    start_capture(qtbot, window)
    rtt = window.rtt
    window.memory.address.setText("0x20010000")
    window.memory.length.setText("4")
    rtt.input.setText("ping")
    rtt._send()
    assert window._lane  # The write is with the worker now.
    window._read()
    assert window._flow is not None and window._deferred[0] == "read"
    qtbot.waitUntil(lambda: idle(window) and window.memory.model.raw == b"SEGG", timeout=10000)
    qtbot.waitUntil(lambda: "[ECHO] ping" in rtt.visible_text(), timeout=5000)


def test_an_elf_dropped_on_the_terminal_page_gives_the_symbol_file(window, tmp_path):
    elf = tmp_path / "app.elf"
    elf.write_bytes(b"\x7fELF")
    window._navigate(RTT)
    mime = QMimeData()
    mime.setUrls([QUrl.fromLocalFile(str(elf))])
    point = window.rect().center()
    enter = QDragEnterEvent(
        point, Qt.DropAction.CopyAction, mime, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier
    )
    window.dragEnterEvent(enter)
    assert enter.isAccepted()
    window.dropEvent(
        QDropEvent(
            point.toPointF(),
            Qt.DropAction.CopyAction,
            mime,
            Qt.MouseButton.LeftButton,
            Qt.KeyboardModifier.NoModifier,
        )
    )
    assert window.rtt.locate.currentIndex() == 2 and Path(window.rtt.elf.text()) == elf
    assert window.program.path() == "" and window._current_page() == "rtt"


def test_rtt_settings_belong_to_the_project_profile(window, tmp_path):
    rtt = window.rtt
    path = tmp_path / "project.json"
    rtt.locate.setCurrentIndex(1)
    rtt.address.setText("0x20010000")
    save_profile(str(path), window._profile_data())
    saved = json.loads(path.read_text(encoding="utf-8"))
    assert saved["rtt"]["locate"] == "address" and saved["rtt"]["address"] == "0x20010000"
    rtt.locate.setCurrentIndex(0)
    rtt.address.setText("")
    assert window._load_profile(str(path))
    assert rtt.locate.currentIndex() == 1 and rtt.address.text() == "0x20010000"
    del saved["rtt"]  # Saved before the terminal page existed.
    path.write_text(json.dumps(saved), encoding="utf-8")
    assert window._load_profile(str(path))
    assert rtt.address.text() == "0x20010000"


def test_terminal_view_preferences_survive_a_restart(qtbot, qapp, tmp_path):
    QStandardPaths.setTestModeEnabled(True)
    settings = tmp_path / "settings.local.json"
    first = MainWindow(demo=True, settings_path=str(settings))
    qtbot.addWidget(first)
    qtbot.waitUntil(lambda: idle(first), timeout=15000)
    first._navigate(RTT)
    first.rtt.settings_button.setChecked(False)
    first.rtt.time_button.setChecked(False)
    first.rtt.input.remember("status")
    first.close()
    second = MainWindow(demo=True, settings_path=str(settings))
    qtbot.addWidget(second)
    try:
        assert second.pages.currentIndex() == RTT
        assert not second.rtt.settings_button.isChecked() and not second.rtt.time_button.isChecked()
        assert second.rtt.input.history == ["status"]
    finally:
        qtbot.waitUntil(lambda: idle(second), timeout=15000)
        second.close()


def test_the_terminal_moves_to_its_own_window_and_back(qtbot, window, tmp_path):
    start_capture(qtbot, window)
    rtt = window.rtt
    click(qtbot, rtt.window_button)
    own = window.rtt_window
    qtbot.waitUntil(lambda: own.isVisible())
    assert window.rtt_detached and rtt.detached and rtt.window() is own
    assert window.rtt_slot.currentWidget() is window.rtt_placeholder
    assert rtt.title.isHidden()  # The window's own title names the page.
    lines = rtt.terminal.line_count()
    qtbot.waitUntil(lambda: rtt.terminal.line_count() > lines, timeout=5000)  # Capture carries on.

    window._navigate(0)
    window.rtt_pill.clicked.emit()  # The status bar shows the terminal's window, not the placeholder.
    assert window.pages.currentIndex() == 0 and own.isVisible()

    # F5 in the terminal's window flashes; the new firmware's start shows up right there.
    generation = rtt.snapshot["generation"]
    firmware = tmp_path / "app.bin"
    firmware.write_bytes(bytes(range(64)))
    choose(qtbot, window, firmware)
    own.flash_requested.emit()
    wait_running(qtbot, window, generation)
    assert window.program.result.level == "success" and window.pages.currentIndex() == 0

    own.close()  # Closing the window puts the page back without interrupting capture.
    assert not window.rtt_detached and not rtt.detached and rtt.window() is window
    assert window.rtt_slot.currentWidget() is rtt and rtt.snapshot["state"] == "running"
    assert window.pages.currentIndex() == 0  # Closing it does not take over the main window.

    window._detach_rtt()
    qtbot.waitUntil(lambda: own.isVisible())
    click(qtbot, rtt.window_button)  # Back to the main window, and shown there.
    assert not window.rtt_detached and window.pages.currentIndex() == RTT and own.isHidden()


def test_the_terminal_window_comes_back_after_a_restart(qtbot, qapp, tmp_path):
    QStandardPaths.setTestModeEnabled(True)
    settings = tmp_path / "settings.local.json"
    first = MainWindow(demo=True, settings_path=str(settings))
    qtbot.addWidget(first)
    first.show()
    qtbot.waitUntil(lambda: idle(first), timeout=15000)
    first._detach_rtt()
    first.rtt_window.resize(740, 500)  # Within the 800 x 600 screen of the test platform.
    first.close()
    assert first.rtt_window is None  # It closes with the main window.
    saved = json.loads(settings.read_text(encoding="utf-8"))["ui"]["rtt_window"]
    assert saved["detached"] is True and saved["geometry"]
    second = MainWindow(demo=True, settings_path=str(settings))
    qtbot.addWidget(second)
    second.show()
    try:
        qtbot.waitUntil(lambda: second.rtt_detached and second.rtt_window.isVisible(), timeout=5000)
        assert second.rtt_window.size().toTuple() == (740, 500)
        assert second.rtt_slot.currentWidget() is second.rtt_placeholder
    finally:
        qtbot.waitUntil(lambda: idle(second), timeout=15000)
        second.close()
    assert second.rtt_window is None
