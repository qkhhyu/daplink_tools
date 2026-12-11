import json
from pathlib import Path

import pytest
from PySide6.QtCore import QMimeData, QStandardPaths, Qt, QUrl
from PySide6.QtGui import QDragEnterEvent, QDropEvent
from PySide6.QtWidgets import QFileDialog

from daplink_tools.settings import load_profile, save_profile
from daplink_tools.ui.main_window import MainWindow
from daplink_tools.ui.theme import STYLE


@pytest.fixture
def window(qtbot, qapp, tmp_path):
    QStandardPaths.setTestModeEnabled(True)
    qapp.setStyle("Fusion")
    qapp.setStyleSheet(STYLE)
    widget = MainWindow(demo=True)
    widget._settings_path = str(tmp_path / "settings.local.json")
    widget.show()
    qtbot.addWidget(widget)
    qtbot.waitUntil(
        lambda: widget.client.ready and not widget.client.busy and widget.connection.probe.count() == 1,
        timeout=15000,
    )
    yield widget
    qtbot.waitUntil(lambda: not widget.client.busy, timeout=10000)
    widget.close()


def connect(qtbot, window):
    qtbot.mouseClick(window.connection.connect_button, Qt.MouseButton.LeftButton)
    qtbot.waitUntil(lambda: window.connected and not window.client.busy, timeout=10000)


def test_startup_keeps_hardware_actions_disabled(window):
    assert not window.connected
    assert window.connection.connect_button.isEnabled()
    assert window.program.inspect.isEnabled()
    assert not window.program.program.isEnabled()
    assert not window.memory.read.isEnabled()
    assert not window.erase.erase_all.isEnabled()


def test_full_ui_program_read_export_and_erase(qtbot, window, tmp_path, monkeypatch):
    errors = []
    monkeypatch.setattr(window, "_show_error", lambda message, **kwargs: errors.append(message))
    plans = []

    def confirm(plan):
        plans.append(plan)
        return True

    monkeypatch.setattr(window, "confirm_plan", confirm)
    connect(qtbot, window)
    assert not window.connection.target.isEnabled()
    firmware = tmp_path / "中文 固件.bin"
    firmware.write_bytes(bytes(range(64)))
    window.program.set_path(str(firmware))
    qtbot.mouseClick(window.program.program, Qt.MouseButton.LeftButton)
    qtbot.waitUntil(
        lambda: "逐字节读回校验通过" in window.log_view.toPlainText() and not window.client.busy,
        timeout=10000,
    )
    assert not plans  # A normal programming action must never open a confirmation dialog.
    assert "0x00000000 — 0x0000003F" in window.program.summary.toPlainText()
    assert "RUNNING" in window.status.text()
    window.navigation.setCurrentRow(1)
    window.memory.length.setText("64")
    qtbot.mouseClick(window.memory.read, Qt.MouseButton.LeftButton)
    qtbot.waitUntil(lambda: len(window.memory.model.raw) == 64 and not window.client.busy, timeout=10000)
    assert window.memory.model.raw == bytes(range(64))
    export = tmp_path / "读出.bin"
    monkeypatch.setattr(QFileDialog, "getSaveFileName", lambda *args: (str(export), ""))
    qtbot.mouseClick(window.memory.export, Qt.MouseButton.LeftButton)
    assert export.read_bytes() == bytes(range(64))
    window.navigation.setCurrentRow(2)
    window.erase.address.setText("0x1")
    window.erase.length.setText("2")
    qtbot.mouseClick(window.erase.erase_range, Qt.MouseButton.LeftButton)
    qtbot.waitUntil(
        lambda: "擦除完成" in window.log_view.toPlainText() and not window.client.busy, timeout=10000
    )
    assert plans[-1]["erase_ranges"] == [{"address": 0, "length": 4096}]
    assert len(plans) == 1 and plans[0]["kind"] == "erase_range"
    window.navigation.setCurrentRow(1)
    qtbot.mouseClick(window.memory.read, Qt.MouseButton.LeftButton)
    qtbot.waitUntil(lambda: window.memory.model.raw == b"\xff" * 64 and not window.client.busy, timeout=10000)
    assert not errors


def test_firmware_preview_does_not_program(qtbot, window, tmp_path, monkeypatch):
    monkeypatch.setattr(window, "confirm_plan", lambda plan: pytest.fail("镜像预览不应弹出执行确认"))
    connect(qtbot, window)
    path = tmp_path / "preview.bin"
    path.write_bytes(b"\x01\x02\x03\x04")
    window.program.set_path(str(path))
    qtbot.mouseClick(window.program.inspect, Qt.MouseButton.LeftButton)
    qtbot.waitUntil(
        lambda: "SHA256：" in window.program.summary.toPlainText() and not window.client.busy,
        timeout=10000,
    )
    assert "开始任务：execute" not in window.log_view.toPlainText()
    window.navigation.setCurrentRow(1)
    window.memory.length.setText("4")
    qtbot.mouseClick(window.memory.read, Qt.MouseButton.LeftButton)
    qtbot.waitUntil(lambda: len(window.memory.model.raw) == 4 and not window.client.busy, timeout=10000)
    assert window.memory.model.raw == b"\xff" * 4


def test_invalid_firmware_address_prevents_one_click_program(qtbot, window, tmp_path, monkeypatch):
    errors = []
    monkeypatch.setattr(window, "_show_error", lambda message, **kwargs: errors.append(message))
    monkeypatch.setattr(window, "confirm_plan", lambda plan: pytest.fail("烧录不应弹出执行确认"))
    connect(qtbot, window)
    path = tmp_path / "invalid-address.bin"
    path.write_bytes(b"\x01\x02\x03\x04")
    window.program.set_path(str(path))
    window.program.base.setText("0x40000000")
    qtbot.mouseClick(window.program.program, Qt.MouseButton.LeftButton)
    qtbot.waitUntil(lambda: bool(errors) and not window.client.busy, timeout=10000)
    assert "0x40000000" in errors[0]
    assert "开始任务：execute" not in window.log_view.toPlainText()


def test_declining_preview_does_not_write(qtbot, window, monkeypatch):
    monkeypatch.setattr(window, "confirm_plan", lambda plan: False)
    connect(qtbot, window)
    window.navigation.setCurrentRow(1)
    window.memory.tabs.setCurrentIndex(1)
    window.memory.data.setPlainText("01 02 03 04")
    qtbot.mouseClick(window.memory.write, Qt.MouseButton.LeftButton)
    qtbot.waitUntil(
        lambda: "放弃操作预览" in window.log_view.toPlainText() and not window.client.busy, timeout=10000
    )
    window.memory.length.setText("4")
    window.memory.tabs.setCurrentIndex(0)
    qtbot.mouseClick(window.memory.read, Qt.MouseButton.LeftButton)
    qtbot.waitUntil(lambda: len(window.memory.model.raw) == 4 and not window.client.busy, timeout=10000)
    assert window.memory.model.raw == b"\xff" * 4


def test_file_drop_selects_without_executing(qtbot, window, tmp_path):
    path = tmp_path / "拖放 固件.hex"
    path.write_text(":00000001FF\n")
    mime = QMimeData()
    mime.setUrls([QUrl.fromLocalFile(str(path))])
    drag = QDragEnterEvent(
        window.rect().center(),
        Qt.DropAction.CopyAction,
        mime,
        Qt.MouseButton.LeftButton,
        Qt.KeyboardModifier.NoModifier,
    )
    window.dragEnterEvent(drag)
    assert drag.isAccepted()
    drop = QDropEvent(
        window.rect().center().toPointF(),
        Qt.DropAction.CopyAction,
        mime,
        Qt.MouseButton.LeftButton,
        Qt.KeyboardModifier.NoModifier,
    )
    window.dropEvent(drop)
    assert Path(window.program.path.text()) == path
    assert not window.connected and not window.client.busy


def test_profile_roundtrip_does_not_connect(window, tmp_path):
    path = tmp_path / "project.json"
    window.connection.frequency.setCurrentIndex(6)
    window.program.base.setText("0x1000")
    save_profile(str(path), window._profile_data())
    window.connection.frequency.setCurrentIndex(0)
    window.program.base.setText("0")
    window._load_profile(str(path))
    assert window.connection.frequency.currentData() == 10_000_000
    assert window.program.base.text() == "0x1000"
    assert not window.connected


def test_profile_rejects_unknown_version(tmp_path):
    path = tmp_path / "bad.json"
    path.write_text(json.dumps({"version": 99}))
    with pytest.raises(Exception, match="版本"):
        load_profile(str(path))


def test_window_renders_all_pages_without_clipped_action_controls(qtbot, window, tmp_path):
    window.resize(1280, 980)
    for index, page in enumerate([window.program, window.memory, window.erase, window.device]):
        window.navigation.setCurrentRow(index)
        qtbot.waitUntil(lambda: window.pages.currentWidget().widget() is page)
        assert page.height() >= page.minimumSizeHint().height()
    window.navigation.setCurrentRow(0)
    assert window.grab().save(str(tmp_path / "window.png"))


def test_worker_crash_clears_connection_and_can_restart(qtbot, window):
    connect(qtbot, window)
    window.client.process.kill()  # This fixture uses the in-memory demo backend only.
    qtbot.waitUntil(lambda: not window.client.ready and not window.connected, timeout=10000)
    assert not window.memory.read.isEnabled()
    assert window.restart.isEnabled()
    qtbot.mouseClick(window.restart, Qt.MouseButton.LeftButton)
    qtbot.waitUntil(lambda: window.client.ready and not window.client.busy, timeout=10000)
    connect(qtbot, window)
    assert window.connected


def test_connection_settings_and_log_can_expand_without_changing_configuration(qtbot, window):
    assert window.connection.advanced.isHidden()
    assert window.log_view.isHidden()
    config = window.connection.raw_config()
    qtbot.mouseClick(window.connection.advanced_toggle, Qt.MouseButton.LeftButton)
    assert not window.connection.advanced.isHidden()
    assert window.connection.raw_config() == config
    qtbot.mouseClick(window.connection.advanced_toggle, Qt.MouseButton.LeftButton)
    assert window.connection.advanced.isHidden()
    qtbot.mouseClick(window.log_toggle, Qt.MouseButton.LeftButton)
    assert not window.log_view.isHidden()
    qtbot.mouseClick(window.log_toggle, Qt.MouseButton.LeftButton)
    assert window.log_view.isHidden()
    window._append_log("ERROR", "故障时应展开日志")
    assert not window.log_view.isHidden() and window.log_toggle.isChecked()


def test_firmware_path_and_bin_address_update_the_preview_state(qtbot, window, tmp_path):
    path = tmp_path / "firmware.bin"
    path.write_bytes(b"1234")
    window.program.set_path(str(path))
    assert window.program.file_title.text() == "firmware.bin"
    assert not window.program.bin_options.isHidden()
    qtbot.mouseClick(window.program.inspect, Qt.MouseButton.LeftButton)
    qtbot.waitUntil(
        lambda: window.program.preview_stack.currentIndex() == 1 and not window.client.busy, timeout=10000
    )
    window.program.base.setText("0x1000")
    assert window.program.preview_stack.currentIndex() == 0
    assert not window.program.summary.toPlainText()
    window.program.set_path(str(tmp_path / "firmware.hex"))
    assert window.program.bin_options.isHidden()


def test_program_action_stays_visible_in_small_window_with_expanded_log(qtbot, window, tmp_path):
    window.resize(1040, 740)
    window.program.set_path(str(tmp_path / "application.bin"))
    window.log_toggle.setChecked(True)
    window._toggle_log()
    qtbot.waitUntil(lambda: window.log_view.isVisible())
    area = window.centralWidget()
    action_position = window.program.program.mapTo(area, window.program.program.rect().center())
    assert area.rect().contains(action_position)
    assert window.program.program.isVisible()
    window.navigation.setCurrentRow(1)
    assert window.program.action_bar.isHidden()
    window.navigation.setCurrentRow(0)
    assert not window.program.action_bar.isHidden()
