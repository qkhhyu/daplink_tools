"""Serial terminal page (docs/serial-api.md#界面): alone, then in the main window with the demo worker."""

from __future__ import annotations

import base64
import json

import pytest
from PySide6.QtCore import QStandardPaths, Qt

from daplink_tools.backends.demo_uart import PORT as SIM_PORT
from daplink_tools.core.models import ToolError
from daplink_tools.ui.main_window import NAVIGATION, PAGES, MainWindow
from daplink_tools.ui.serial_page import SerialPage

TERMINAL = PAGES.index("rtt")  # The key stays "rtt" so saved settings keep working.
CONFIG = {
    "baudrate": 115200,
    "bytesize": 8,
    "parity": "none",
    "stopbits": 1,
    "flow_control": "none",
    "dtr": True,
    "rts": True,
    "encoding": "utf-8",
    "newline": "lf",
    "auto_reopen": True,
}
PORTS = {
    "driver": {"state": "available", "version": "3.5", "code": None, "message": ""},
    "ports": [
        {
            "port": "COM3",
            "description": "USB-Enhanced-SERIAL CH343",
            "kind": "usb",
            "vid": 0x1A86,
            "pid": 0x55D3,
            "serial_number": "5A9B",
            "probe": None,
            "open": False,
        },
        {
            "port": "COM25",
            "description": "USB 串行设备",
            "kind": "usb",
            "vid": 0x0D28,
            "pid": 0x0204,
            "serial_number": "SN-1",
            "probe": {"probe_type": "cmsisdap", "probe_id": "SN-1"},
            "open": False,
        },
    ],
}


def opened(**changes) -> dict:
    snapshot = {
        "port": "COM25",
        "state": "open",
        "reason": "user",
        "error": "",
        "stream_id": "s1",
        "generation": 1,
        "config": dict(CONFIG),
        "device": {"description": "USB 串行设备"},
        "rx_bytes": 0,
        "tx_bytes": 0,
        "record_files": [],
    }
    snapshot.update(changes)
    return snapshot


def data(text: str, stream: str = "s1") -> dict:
    raw = text.encode("utf-8")
    return {
        "event": "serial_data",
        "port": "COM25",
        "stream_id": stream,
        "direction": "rx",
        "data_b64": base64.b64encode(raw).decode("ascii"),
        "text": text,
        "time": "2026-12-22T08:00:00.000+00:00",
    }


@pytest.fixture
def page(qtbot, qapp):
    widget = SerialPage()
    widget.resize(1200, 800)
    widget.show()
    qtbot.addWidget(widget)
    widget.set_worker_ready(True)
    return widget


def test_the_probe_port_is_marked_and_chosen_but_never_another(page):
    page.set_ports(PORTS)
    assert page.selected_port() == "" and not page.open_button.isEnabled()  # No probe: nothing guessed.
    page.set_probe("SN-1")
    assert page.selected_port() == "COM25"
    assert page.port_combo.itemText(1) == "COM25 · USB 串行设备 · 当前探针"
    assert page.port_combo.itemText(0) == "COM3 · USB-Enhanced-SERIAL CH343"
    assert page.open_button.isEnabled() and page.open_button.text() == "打开"
    page.port_combo.setCurrentIndex(0)
    page._port_chosen(0)
    page.set_ports(PORTS)  # A refresh keeps the operator's choice.
    assert page.selected_port() == "COM3"
    page.set_ports({"driver": {"state": "missing", "message": "未安装 pyserial"}, "ports": []})
    assert page.port_combo.placeholderText() == "串口不可用"


def test_open_parameters_check_what_the_worker_would_refuse(page, tmp_path):
    with pytest.raises(ToolError, match="请先选择串口"):
        page.open_params()
    page.set_probe("SN-1")
    page.set_ports(PORTS)
    page.baud.setCurrentText("12")
    with pytest.raises(ToolError, match="波特率"):
        page.open_params()
    page.baud.setCurrentText("921600")
    page.encoding.setCurrentText("no-such-codec")
    with pytest.raises(ToolError, match="未知的文本编码"):
        page.open_params()
    page.encoding.setCurrentText("gb18030")
    page.record_dir.setText(str(tmp_path))
    params = page.open_params()
    assert params["port"] == "COM25" and params["baudrate"] == 921600 and params["encoding"] == "gb18030"
    assert params["record_dir"] == str(tmp_path) and params["record_max_bytes"] == 10 * 1024 * 1024
    page.record_text.setChecked(False)
    page.record_raw.setChecked(False)
    assert "record_dir" not in page.open_params()  # No log files.


def test_an_open_port_takes_line_settings_at_once_and_only_the_changed_ones(page, qtbot):
    page.set_probe("SN-1")
    page.set_ports(PORTS)
    changes = []
    page.settings_changed.connect(changes.append)
    page.baud.setCurrentText("921600")
    page._live_changed()
    assert changes == []  # Closed: the next opening uses it.
    page.set_snapshot(opened())
    assert page.baud.currentText() == "115200"  # The settings in use.
    assert page.state_title.text() == "COM25 · 115200 8N1"
    assert not page.port_combo.isEnabled() and not page.record_dir.isEnabled()
    assert page.open_button.text() == "关闭"
    page.baud.setCurrentText("921600")
    page._live_changed()
    page.parity.setCurrentIndex(page.parity.findData("even"))
    page._live_changed()
    assert changes == [{"baudrate": 921600}, {"baudrate": 921600, "parity": "even"}]
    page.set_snapshot(opened(reason="settings", config={**CONFIG, "baudrate": 921600, "parity": "even"}))
    assert page.state_title.text() == "COM25 · 921600 8E1"
    page.flow.setCurrentIndex(page.flow.findData("rtscts"))
    page._live_changed()
    assert changes[-1] == {"flow_control": "rtscts"}
    page.set_snapshot(page.snapshot)  # The worker refused it: the page shows what the port uses.
    assert page.flow.currentData() == "none"


def test_received_text_follows_the_stream_and_the_line_ending_setting(page):
    page.set_snapshot(opened(config={**CONFIG, "newline": "any"}))
    page.handle_event(data("old stream\n", stream="s0"))
    page.handle_event(data("a\rb\r"))
    page.handle_event(data("\nc\r\n"))
    text = page.visible_text()
    assert "old stream" not in text
    assert [line.split(maxsplit=2)[-1] for line in text.splitlines() if line.split()[-1] in "abc"] == [
        "a",
        "b",
        "c",
    ]
    page.handle_event({"event": "serial_gap", "port": "COM25", "dropped_events": 3, "dropped_bytes": 2048})
    assert "跳过 3 包（约 2.0 KiB）" in page.visible_text()
    assert page.rx_bytes == len("a\rb\r\nc\r\n") + 2048


def test_a_partial_write_is_reported_with_what_may_repeat(page):
    page.set_snapshot(opened())
    page.sent(
        {
            "written": 3,
            "complete": False,
            "remaining_b64": base64.b64encode(b"xyz").decode(),
            "uncertain_bytes": 2,
        }
    )
    text = page.visible_text()
    assert "只写出 3 字节，3 字节未确认发出" in text and "其中 2 字节可能已部分发出" in text
    assert page.tx_bytes == 3


def test_sending_encodes_with_the_port_encoding_and_the_chosen_line_ending(page):
    page.set_snapshot(opened(config={**CONFIG, "encoding": "gb18030"}))
    sent = []
    page.send_bytes_requested.connect(sent.append)
    page.input.setText("温度")
    page._send()
    assert sent == ["温度\r\n".encode("gb18030")]  # CR LF by default, as device shells expect.
    page.send_mode.setCurrentIndex(1)
    page.input.setText("01 02 0a")
    page._send()
    assert sent[-1] == b"\x01\x02\x0a"
    page.set_snapshot(
        opened(state="disconnected", reason="unplugged", error="端口已消失：COM25，等待重新打开")
    )
    assert not page.send_button.isEnabled()
    assert page.state_title.text() == "COM25 · 等待重新打开"


def test_a_worker_restart_closes_the_port_on_the_page(page):
    page.set_snapshot(opened(record_keep=False, record_files=["x.log"], record_path="x.log"))
    page.worker_stopped()
    assert page.snapshot["state"] == "closed" and not page.snapshot["enabled"]
    assert page.snapshot["record_files"] == []  # Unkept logs are deleted on the worker's way out.
    assert "工作进程已重启，端口已关闭" in page.visible_text()
    assert page.open_button.text() == "打开" and not page.open_button.isEnabled()


def test_the_settings_go_into_the_project_and_back(page, qtbot, qapp, tmp_path):
    page.set_probe("SN-1")
    page.set_ports(PORTS)
    page.baud.setCurrentText("460800")
    page.newline.setCurrentIndex(page.newline.findData("any"))
    page.dtr.setChecked(False)
    page.record_dir.setText(str(tmp_path))
    page.record_raw.setChecked(False)
    saved = json.loads(json.dumps(page.config_data()))
    assert saved["port"] == "COM25" and saved["baudrate"] == "460800" and saved["dtr"] is False
    other = SerialPage()
    qtbot.addWidget(other)
    other.apply_config(saved)
    other.set_ports(PORTS)  # The remembered port is chosen once it is listed, even without the probe.
    assert other.selected_port() == "COM25"
    assert other.baud.currentText() == "460800" and other.newline.currentData() == "any"
    assert not other.dtr.isChecked() and other.record_dir.text() == str(tmp_path)
    assert other.record_text.isChecked() and not other.record_raw.isChecked()
    other.apply_config({"baudrate": True, "dtr": "no", "record_dir": 5})  # Wrong types are skipped.
    assert other.baud.currentText() == "460800" and not other.dtr.isChecked()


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


def open_port(qtbot, window, tmp_path):
    window._navigate(TERMINAL)
    window.rtt.mode_switch.setCurrentIndex(1)
    window.rtt._mode_clicked(1)
    serial = window.serial
    assert window.terminal_mode == "serial" and window.terminal_slot.currentIndex() == 1
    qtbot.waitUntil(lambda: serial.port_combo.findData(SIM_PORT) >= 0, timeout=5000)
    index = serial.port_combo.findData(SIM_PORT)
    if serial.selected_port() != SIM_PORT:
        serial.port_combo.setCurrentIndex(index)
        serial._port_chosen(index)
    serial.record_dir.setText(str(tmp_path / "serial"))
    click(qtbot, serial.open_button)
    qtbot.waitUntil(lambda: serial.snapshot.get("state") == "open", timeout=5000)
    return serial


def test_the_terminal_entry_switches_between_rtt_and_a_serial_port(qtbot, window, tmp_path):
    assert NAVIGATION[TERMINAL] == ("终端", "terminal")
    serial = open_port(qtbot, window, tmp_path)
    assert "当前探针" in serial.port_combo.currentText()  # The demo probe's own UART.
    assert serial.state_title.text() == f"{SIM_PORT} · 115200 8N1"
    serial.input.setText("ping")
    serial._send()
    qtbot.waitUntil(lambda: "pong" in serial.visible_text(), timeout=5000)
    assert "› ping" in serial.visible_text()
    serial.baud.setCurrentText("921600")
    serial._live_changed()
    qtbot.waitUntil(lambda: (serial.snapshot.get("config") or {}).get("baudrate") == 921600, timeout=5000)
    assert "设置已修改" in serial.visible_text()
    window._connect_clicked()
    qtbot.waitUntil(lambda: idle(window) and window.connected, timeout=10000)
    window._control("reset")  # The port keeps receiving while the worker resets the target.
    qtbot.waitUntil(lambda: "[UART] Demo boot" in serial.visible_text(), timeout=10000)
    qtbot.waitUntil(lambda: idle(window), timeout=10000)
    window.rtt.mode_switch.setCurrentIndex(0)
    window.rtt._mode_clicked(0)  # Switching pages does not close the port.
    serial.mode_switch.setCurrentIndex(0)
    serial._mode_clicked(0)
    assert window.terminal_mode == "rtt" and serial.snapshot["state"] == "open"
    window._set_terminal_mode("serial")
    click(qtbot, serial.open_button)
    qtbot.waitUntil(lambda: serial.snapshot.get("state") == "closed", timeout=5000)
    files = sorted((tmp_path / "serial").glob("serial-SIM-UART0-*.log"))
    assert files, list((tmp_path / "serial").iterdir())
    text = files[0].read_text(encoding="utf-8")
    assert "pong" in text and "   › ping" in text and "[UART] Demo boot" in text
    assert f"已关闭串口 {SIM_PORT}" in window.console.toPlainText()


def test_serial_errors_show_on_the_page(qtbot, window, tmp_path):
    serial = open_port(qtbot, window, tmp_path)
    window._serial_request("serial_open", {"port": SIM_PORT})
    qtbot.waitUntil(lambda: "无法打开串口" in window.console.toPlainText(), timeout=5000)
    assert serial.banner.title.text() == "无法打开串口" and "已经打开" in serial.banner.body.text()
    assert serial.snapshot["state"] == "open"  # The open port is untouched.
    window._serial_request("serial_set", {"port": SIM_PORT, "baudrate": 3})
    qtbot.waitUntil(lambda: "设置没有生效" in window.console.toPlainText(), timeout=5000)
    assert serial.baud.currentText() == "115200"
    click(qtbot, serial.open_button)
    qtbot.waitUntil(lambda: serial.snapshot.get("state") == "closed", timeout=5000)


def test_the_serial_terminal_has_its_own_window_and_remembers_it(qtbot, qapp, tmp_path):
    QStandardPaths.setTestModeEnabled(True)
    settings = tmp_path / "settings.local.json"
    first = MainWindow(demo=True, settings_path=str(settings))
    qtbot.addWidget(first)
    first.show()
    qtbot.waitUntil(lambda: idle(first), timeout=15000)
    first._navigate(TERMINAL)
    first._set_terminal_mode("serial")
    click(qtbot, first.serial.window_button)
    assert first.serial_detached and first.serial_slot.currentWidget() is first.serial_placeholder
    assert first.serial_window.isVisible() and first.serial.mode_switch.isHidden()
    first.serial_window.close()  # Closing the window puts the page back.
    assert not first.serial_detached and first.serial_slot.currentWidget() is first.serial
    click(qtbot, first.serial.window_button)
    first.close()
    saved = json.loads(settings.read_text(encoding="utf-8"))["ui"]
    assert saved["terminal"] == "serial" and saved["serial_window"]["detached"] is True
    second = MainWindow(demo=True, settings_path=str(settings))
    qtbot.addWidget(second)
    second.show()
    try:
        qtbot.waitUntil(lambda: second.serial_detached, timeout=5000)
        assert second.terminal_mode == "serial" and second.pages.currentIndex() == TERMINAL
    finally:
        qtbot.waitUntil(lambda: idle(second), timeout=15000)
        second.close()
