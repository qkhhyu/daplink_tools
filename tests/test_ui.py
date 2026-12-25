import json
import os
import shutil
from pathlib import Path

import pytest
from intelhex import IntelHex
from PySide6.QtCore import QMimeData, QPoint, QStandardPaths, Qt, QUrl
from PySide6.QtGui import QColor, QDragEnterEvent, QDropEvent
from PySide6.QtWidgets import QFileDialog, QVBoxLayout, QWidget

from daplink_tools.core.models import ToolError
from daplink_tools.settings import load_profile, save_profile
from daplink_tools.ui import theme
from daplink_tools.ui.main_window import PAGES, MainWindow
from daplink_tools.ui.pages import PlanDialog
from daplink_tools.ui.widgets import AutoStack, HexTableModel, human_size, label, union_size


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


def choose(qtbot, window, path):
    """The same path a file dialog, a drop or the recent list takes."""
    window._choose_firmware(str(path))
    qtbot.waitUntil(
        lambda: window._image is not None or window.program.detail.currentIndex() == 1, timeout=5000
    )


def hex_file(path, chunks):
    image = IntelHex()
    for address, data in chunks:
        image.puts(address, data)
    image.write_hex_file(str(path))
    return path


def connect(qtbot, window):
    click(qtbot, window.connection.connect_button)
    qtbot.waitUntil(lambda: idle(window) and window.connected, timeout=10000)


def drop(window, path):
    mime = QMimeData()
    mime.setUrls([QUrl.fromLocalFile(str(path))])
    enter = QDragEnterEvent(
        window.rect().center(),
        Qt.DropAction.CopyAction,
        mime,
        Qt.MouseButton.LeftButton,
        Qt.KeyboardModifier.NoModifier,
    )
    window.dragEnterEvent(enter)
    assert enter.isAccepted()
    window.dropEvent(
        QDropEvent(
            window.rect().center().toPointF(),
            Qt.DropAction.CopyAction,
            mime,
            Qt.MouseButton.LeftButton,
            Qt.KeyboardModifier.NoModifier,
        )
    )


def test_startup_waits_for_a_file_and_keeps_device_controls_off(window):
    assert not window.connected
    assert window.program.views.currentIndex() == 0  # Drop zone and recent files
    assert not window.program.program_button.isEnabled()
    assert window.connection.connect_button.isEnabled()
    assert window.memory.read_button.isEnabled()  # Reading connects on demand.
    assert not any(control.isEnabled() for control in window.device.controls)
    assert window.device.views.currentIndex() == 0


def test_one_click_flash_connects_programs_verifies_and_reads_back(qtbot, window, tmp_path, monkeypatch):
    monkeypatch.setattr(window, "confirm_plan", lambda plan: pytest.fail("烧录不应弹出确认"))
    firmware = tmp_path / "中文 固件.bin"
    firmware.write_bytes(bytes(range(64)))
    choose(qtbot, window, firmware)
    assert window.program.program_button.isEnabled() and not window.connected
    assert "将自动连接" in window.program.hint.text()
    click(qtbot, window.program.program_button)
    qtbot.waitUntil(lambda: idle(window) and not window.program.result.isHidden(), timeout=10000)
    assert window.connected
    assert window.program.result.level == "success", window.program.result.text()
    assert "烧录完成" in window.program.result.text()
    assert "运行中" in window.connection.state.full_text()
    assert window.program.file_state.text().startswith("已于")
    assert "→ execute" in log(window)

    window._navigate(1)
    window.memory.length.setText("64")
    click(qtbot, window.memory.read_button)
    qtbot.waitUntil(lambda: idle(window) and len(window.memory.model.raw) == 64, timeout=10000)
    assert window.memory.model.raw == bytes(range(64))
    export = tmp_path / "读出.bin"
    monkeypatch.setattr(QFileDialog, "getSaveFileName", lambda *args: (str(export), ""))
    click(qtbot, window.memory.export_button)
    assert export.read_bytes() == bytes(range(64))


def test_choosing_a_file_previews_it_without_touching_the_target(qtbot, window, tmp_path):
    path = hex_file(tmp_path / "two.hex", [(0x0, b"\x01" * 16), (0x2000, b"\x02" * 32)])
    choose(qtbot, window, path)
    assert window._image["segments"] == [{"address": 0, "length": 16}, {"address": 0x2000, "length": 32}]
    assert window.program.stat_segments.text() == "2"
    assert window.program.segments.rowCount() == 2
    assert "→ connect" not in log(window) and "→ prepare" not in log(window)
    assert not window.connected
    assert window.windowTitle().startswith("two.hex — DAPLink Tools")  # The taskbar names the firmware.


def test_the_hex_view_fades_filler_and_marks_what_changed_since_the_last_read(qapp):
    model = HexTableModel()
    first = bytes([0x00, 0xFF, 0x41, 0x10] * 4)
    model.set_data(0x20000000, first)
    assert not model.compared
    second = bytearray(first)
    second[2] = 0x42
    model.set_data(0x20000000, bytes(second))
    assert model.compared and model.changed_count == 1 and model.changed(2) and not model.changed(3)
    current = theme.current()

    def color(column: int) -> str:
        return model.data(model.index(0, column), Qt.ItemDataRole.ForegroundRole).name()

    # Zeros fade, erased Flash fades more, a changed byte is red; data keeps the text colour.
    assert [color(1), color(2), color(3), color(4)] == [
        QColor(current.text_muted).name(),
        QColor(current.border_hover).name(),
        QColor(current.danger).name(),
        QColor(current.text).name(),
    ]
    tip = model.data(model.index(0, 3), Qt.ItemDataRole.ToolTipRole)
    assert tip.splitlines() == [
        "0x20000002",
        "u8   0x42 · 66 · 'B'",
        "u16  0x1042 · 4162",
        "u32  0xFF001042 · 4278194242",
        "上次读取为 0x41",
    ]
    model.set_data(0x20000002, bytes(second[2:6]))  # Part of the same addresses, unchanged.
    assert model.compared and model.changed_count == 0
    model.set_data(0x30000000, b"\x01")  # Elsewhere: nothing to compare with.
    assert not model.compared


def test_memory_reads_say_whether_the_data_changed_since_the_last_one(qtbot, window):
    memory = window.memory
    assert memory.table_stack.currentWidget() is memory.empty
    window._navigate(1)
    memory.length.setText("16")
    click(qtbot, memory.read_button)
    qtbot.waitUntil(lambda: idle(window) and memory.summary.text().startswith("0x00000000"), timeout=10000)
    assert memory.table_stack.currentWidget() is memory.table and "上次" not in memory.summary.text()
    click(qtbot, memory.read_button)
    qtbot.waitUntil(lambda: idle(window) and "上次读取" in memory.summary.text(), timeout=10000)
    assert memory.summary.text().endswith("与上次读取相同")


def test_flashing_progress_estimates_the_time_left_and_lists_open_below(qtbot, window):
    program = window.program
    program.set_progress("准备中…", None)
    program.set_elapsed(3.0)
    assert program.elapsed.text() == "3.0 s"
    program.set_progress("写入", 40)
    program.set_elapsed(8.0)
    assert program.elapsed.text() == "8.0 s · 约剩 12 s"
    combo = window.connection.target
    combo.showPopup()
    popup = combo.view().window()
    qtbot.waitUntil(popup.isVisible)
    assert popup.geometry().top() >= combo.mapToGlobal(combo.rect().bottomLeft()).y()  # Like Windows.
    combo.hidePopup()


def test_the_build_partitions_colour_the_map_and_fill_the_table(qtbot, qapp, window, tmp_path):
    build = tmp_path / "build"
    build.mkdir()
    (build / "partitions.yml").write_text(
        "mcuboot:\n  address: 0x0\n  region: flash_primary\n  size: 0x4000\n"
        "app:\n  address: 0x4000\n  region: flash_primary\n  size: 0x8000\n"
        "settings_storage:\n  address: 0xC000\n  region: flash_primary\n  size: 0x2000\n",
        encoding="utf-8",
    )
    path = hex_file(
        build / "merged.hex", [(0x0, b"\x01" * 0x100), (0x3F00, b"\x02" * 0x200), (0x20000, b"\x03" * 4)]
    )
    choose(qtbot, window, path)
    program = window.program
    assert program.segments.isHidden() and not program.partition_table.isHidden()
    assert "partitions.yml" in program.map_note.text()
    assert [p["name"] for p in program.memory_map.partitions()] == ["mcuboot", "app", "settings_storage"]
    table = program.partition_table

    def rows() -> list[list[str]]:
        return [[table.item(row, column).text() for column in range(5)] for row in range(table.rowCount())]

    # A segment across a partition boundary counts in both; the last one lies in no partition.
    assert rows() == [
        ["mcuboot", "0x00000000", "0x00003FFF", "16.0 KiB", "512 B · 3%"],
        ["app", "0x00004000", "0x0000BFFF", "32.0 KiB", "256 B · <1%"],
        ["settings_storage", "0x0000C000", "0x0000DFFF", "8.0 KiB", "不写入"],
        ["分区外", "0x00020000", "0x00020003", "4 B", "4 B"],
    ]
    assert union_size([(0, 10), (5, 20), (30, 31)]) == 21  # Two images over the same bytes count once.
    window._set_theme("dark")  # The swatches are painted again in the dark steps.
    assert rows()[0][0] == "mcuboot" and not table.item(0, 0).icon().isNull()
    (build / "partitions.yml").unlink()
    choose(qtbot, window, hex_file(build / "other.hex", [(0x0, b"\x01" * 16)]))
    assert not program.segments.isHidden() and program.partition_table.isHidden()
    assert program.memory_map.partitions() == []


def test_a_hex_away_from_its_build_is_coloured_by_its_mcuboot_image(qtbot, window, tmp_path, signed_image):
    app = signed_image(b"\x5a" * 0x300, version=(0, 0, 6, 0))
    choose(qtbot, window, hex_file(tmp_path / "merged.hex", [(0x0, b"\x01" * 0x200), (0xC000, app)]))
    program, table = window.program, window.program.partition_table
    assert "分区按镜像推断" in program.map_note.text() and "partitions.yml" in program.map_note.toolTip()
    assert [p["role"] for p in program.memory_map.partitions()] == ["boot", "app"]
    assert program.memory_map.rows()[0]["name"] == "镜像范围"  # No region yet: the image frames itself.
    assert program.segments.isHidden() and not table.isHidden()
    assert [[table.item(row, column).text() for column in (0, 4)] for row in range(table.rowCount())] == [
        ["引导程序", "512 B · 1%"],
        ["应用镜像", f"{human_size(len(app))} · 100%"],
    ]
    assert "0.0.6+0" in table.item(1, 0).toolTip()
    # A table beside it whose slots do not hold this image belongs to another firmware.
    (tmp_path / "partitions.yml").write_text(
        "mcuboot:\n  address: 0x0\n  region: flash_primary\n  size: 0xD000\n"
        "app:\n  address: 0xD000\n  region: flash_primary\n  size: 0x20000\n",
        encoding="utf-8",
    )
    choose(qtbot, window, hex_file(tmp_path / "again.hex", [(0x0, b"\x01" * 0x200), (0xC000, app)]))
    assert program.map_note.text().startswith("分区表与固件不符，分区按镜像推断")
    assert "不是这个固件的分区表" in program.map_note.toolTip()
    assert [p["name"] for p in program.memory_map.partitions()] == ["引导程序", "应用镜像"]


def test_each_page_has_its_hue_in_the_rail_and_by_its_title(qapp, window):
    for index in range(len(PAGES)):
        section = window.nav.button(index).property("section")
        assert section in theme.SECTIONS
        assert f'QToolButton#navButton[section="{section}"]:checked' in qapp.styleSheet()
    assert window.program.badge.property("section") == "program" and not window.program.badge.isHidden()
    assert window.rtt.badge.isHidden() and window.serial.badge.isHidden()  # Their header stays compact.
    assert theme.color("section:erase:rail") == theme.SECTIONS["erase"][1]
    assert theme.color("accent") == theme.current().accent


def test_out_of_range_bin_address_is_rejected_before_writing(qtbot, window, tmp_path, monkeypatch):
    monkeypatch.setattr(window, "confirm_plan", lambda plan: pytest.fail("烧录不应弹出确认"))
    path = tmp_path / "invalid-address.bin"
    path.write_bytes(b"\x01\x02\x03\x04")
    choose(qtbot, window, path)
    window.program.base.setText("0x40000000")
    qtbot.waitUntil(
        lambda: window._image is not None and window._image["segments"][0]["address"] == 0x40000000
    )
    click(qtbot, window.program.program_button)
    qtbot.waitUntil(lambda: idle(window) and not window.program.result.isHidden(), timeout=10000)
    assert window.program.result.level == "error"
    assert "0x40000000" in window.program.result.text()
    assert "→ execute" not in log(window)
    window.program.base.setText("0")  # A fix to the address retires the stale error.
    assert window.program.result.isHidden()
    assert not window.program.program_button.isEnabled()  # Until the new address is previewed.
    qtbot.waitUntil(lambda: window._image is not None and window._image["segments"][0]["address"] == 0)
    window._flash()
    qtbot.waitUntil(lambda: idle(window) and not window.program.result.isHidden(), timeout=10000)
    assert window.program.result.level == "success"
    choose(qtbot, window, hex_file(tmp_path / "other.hex", [(0, b"\x01")]))
    assert window.program.result.isHidden()  # The result belonged to the previous file.


def test_unreadable_bin_address_blocks_flashing(qtbot, window, tmp_path):
    path = tmp_path / "app.bin"
    path.write_bytes(b"1234")
    choose(qtbot, window, path)
    assert not window.program.bin_row.isHidden()
    window.program.base.setText("xyz")
    qtbot.waitUntil(lambda: window.program.detail.currentIndex() == 1, timeout=5000)
    assert window.program.base.property("invalid") is True
    assert not window.program.program_button.isEnabled()
    choose(qtbot, window, hex_file(tmp_path / "app.hex", [(0, b"1234")]))
    assert window.program.bin_row.isHidden()
    assert window.program.program_button.isEnabled()


def test_configuration_region_is_flagged_and_refused(qtbot, window, tmp_path):
    connect(qtbot, window)  # Learns the memory map.
    path = hex_file(
        tmp_path / "with-uicr.hex", [(0x0, b"\x01\x02\x03\x04"), (0x00FFD000, b"\xff\xff\xff\xfe")]
    )
    choose(qtbot, window, path)
    assert "UICR" in window.program.map_note.text()
    click(qtbot, window.program.program_button)
    qtbot.waitUntil(lambda: idle(window) and not window.program.result.isHidden(), timeout=10000)
    assert window.program.result.level == "error"
    assert "配置区 UICR" in window.program.result.text()
    assert "→ execute" not in log(window)


def test_erase_range_reviews_aligned_plan_and_erases(qtbot, window, tmp_path, monkeypatch):
    firmware = tmp_path / "app.bin"
    firmware.write_bytes(bytes(range(64)))
    choose(qtbot, window, firmware)
    window._flash()
    qtbot.waitUntil(lambda: idle(window) and window.program.result.level == "success", timeout=10000)
    plans = []
    monkeypatch.setattr(window, "confirm_plan", lambda plan: plans.append(plan) or True)
    window._navigate(2)
    window.erase.address.setText("0x1")
    window.erase.length.setText("2")
    assert "预计擦除 0x00000000 – 0x00000FFF" in window.erase.preview.text()
    click(qtbot, window.erase.erase_range_button)
    qtbot.waitUntil(lambda: idle(window) and not window.erase.banner.isHidden(), timeout=10000)
    assert [plan["erase_ranges"] for plan in plans] == [[{"address": 0, "length": 4096}]]
    assert window.erase.banner.level == "success"
    window._navigate(1)
    window.memory.length.setText("64")
    window._read()
    qtbot.waitUntil(lambda: idle(window) and window.memory.model.raw == b"\xff" * 64, timeout=10000)


@pytest.mark.parametrize("confirm", [False, True])
def test_recover_from_disconnected_erase_page(qtbot, window, monkeypatch, confirm):
    def review(dialog):
        assert dialog.cancel_button.isDefault()
        assert not dialog.confirm_button.isEnabled()
        dialog.confirmation.setText("recover")
        assert not dialog.confirm_button.isEnabled()
        if confirm:
            dialog.confirmation.setText("RECOVER")
            assert dialog.confirm_button.isEnabled()
            click(qtbot, dialog.confirm_button)
        else:
            click(qtbot, dialog.cancel_button)
        return dialog.result()

    monkeypatch.setattr(PlanDialog, "exec", review)
    window._navigate(2)
    assert not window.connected
    click(qtbot, window.erase.recover_button)
    qtbot.waitUntil(lambda: idle(window), timeout=10000)
    assert not window.connected
    assert "→ prepare" in log(window) and "→ connect" not in log(window)
    assert ("→ recover" in log(window)) == confirm
    if confirm:
        assert window.erase.banner.level == "success"
        assert "1,560,576" in log(window)
    else:
        assert "→ discard" in log(window)


def test_declining_a_write_leaves_memory_unchanged(qtbot, window, monkeypatch):
    monkeypatch.setattr(window, "confirm_plan", lambda plan: False)
    window._navigate(1)
    window.memory.mode.setCurrentIndex(1)
    window.memory.write_address.setText("0x20000000")
    window.memory.data.setPlainText("01 02 03 04")
    assert window.memory.data_hint.text() == "4 字节"
    click(qtbot, window.memory.write_button)
    qtbot.waitUntil(lambda: idle(window) and "已放弃操作" in log(window), timeout=10000)
    assert "→ execute" not in log(window)
    window.memory.mode.setCurrentIndex(0)
    window.memory.address.setText("0x20000000")
    window.memory.length.setText("4")
    click(qtbot, window.memory.read_button)
    qtbot.waitUntil(lambda: idle(window) and len(window.memory.model.raw) == 4, timeout=10000)
    assert window.memory.model.raw == b"\x00" * 4


def test_dropped_files_are_selected_without_executing(qtbot, window, tmp_path):
    firmware = tmp_path / "拖放 固件.hex"
    hex_file(firmware, [(0, b"\x01\x02")])
    window._navigate(2)
    drop(window, firmware)
    assert Path(window.program.path()) == firmware
    assert window.pages.currentIndex() == 0
    data = tmp_path / "data.bin"
    data.write_bytes(b"\x05")
    window._navigate(1)
    window.memory.mode.setCurrentIndex(1)
    drop(window, data)
    assert window.memory.file.text() == str(data)
    assert window.memory.source.currentIndex() == 1
    assert Path(window.program.path()) == firmware
    assert not window.connected and "→ connect" not in log(window)


def test_recent_files_are_deduplicated_capped_and_selectable(qtbot, window, tmp_path):
    files = []
    for index in range(10):
        path = tmp_path / f"fw{index}.bin"
        path.write_bytes(b"\x00" * 4)
        files.append(path)
    for path in [files[0], files[1], files[0]]:
        choose(qtbot, window, path)
    assert [Path(item) for item in window._recent] == [files[0], files[1]]
    window._set_firmware("")
    assert window.program.recent_list.count() == 2
    second = window.program.recent_list.item(1)
    rect = window.program.recent_list.visualItemRect(second)
    qtbot.mouseClick(window.program.recent_list.viewport(), Qt.MouseButton.LeftButton, pos=rect.center())
    assert Path(window.program.path()) == files[1]
    for path in files:
        choose(qtbot, window, path)
    assert len(window._recent) == 8 and Path(window._recent[0]) == files[-1]


def test_rebuilt_file_is_reinspected_and_marked_updated(qtbot, window, tmp_path):
    path = tmp_path / "build.bin"
    path.write_bytes(b"\x01" * 4)
    choose(qtbot, window, path)
    assert window._image["size"] == 4
    path.write_bytes(b"\x02" * 8)
    stat = path.stat()
    os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns + 2_000_000_000))
    qtbot.waitUntil(lambda: window._image is not None and window._image["size"] == 8, timeout=8000)
    assert "已更新" in window.program.file_state.text()
    assert "固件已更新" in log(window)


def test_profile_roundtrip_does_not_connect_and_leaves_out_window_state(window, tmp_path):
    path = tmp_path / "project.json"
    window.connection.frequency.setCurrentIndex(window.connection.frequency.findData(4_000_000))
    window.program.base.setText("0x1000")
    window.erase.length.setText("0x2000")
    save_profile(str(path), window._profile_data())
    assert "ui" not in json.loads(path.read_text(encoding="utf-8"))
    window.connection.frequency.setCurrentIndex(0)
    window.program.base.setText("0")
    window.erase.length.setText("1")
    assert window._load_profile(str(path))
    assert window.connection.frequency.currentData() == 4_000_000
    assert window.program.base.text() == "0x1000"
    assert window.erase.length.text() == "0x2000"
    assert not window.connected


def test_profile_rejects_unknown_version(tmp_path):
    path = tmp_path / "bad.json"
    path.write_text(json.dumps({"version": 99}))
    with pytest.raises(Exception, match="版本"):
        load_profile(str(path))


def test_window_state_is_restored_on_next_start(qtbot, qapp, tmp_path):
    settings = tmp_path / "settings.local.json"
    firmware = tmp_path / "keep.bin"
    firmware.write_bytes(b"\x01\x02")
    first = MainWindow(demo=True, settings_path=str(settings))
    qtbot.addWidget(first)
    qtbot.waitUntil(lambda: idle(first), timeout=15000)
    choose(qtbot, first, firmware)
    first._set_theme("dark")
    first._navigate(2)
    first.close()
    assert settings.exists()
    second = MainWindow(demo=True, settings_path=str(settings))
    qtbot.addWidget(second)
    try:
        assert Path(second.program.path()) == firmware
        assert [Path(item) for item in second._recent] == [firmware]
        assert second.pages.currentIndex() == 2
        assert theme.current().name == "dark"
    finally:
        second._set_theme("light")
        qtbot.waitUntil(lambda: idle(second), timeout=15000)
        second.close()


def test_a_project_folder_can_move_to_another_place_or_computer(qtbot, window, tmp_path, rtt_log_dir):
    folder = tmp_path / "work" / "project"
    firmware = folder / "build" / "app.bin"
    firmware.parent.mkdir(parents=True)
    firmware.write_bytes(b"\x01\x02")
    choose(qtbot, window, firmware)
    window.rtt.set_elf(str(tmp_path / "work" / "shared" / "app.elf"))  # Beside the project folder
    window.save_project(str(folder / "daplink-project.json"))
    saved = json.loads((folder / "daplink-project.json").read_text(encoding="utf-8"))
    assert saved["program"]["path"] == "build/app.bin"
    assert saved["rtt"]["elf"] == "../shared/app.elf"
    assert saved["rtt"]["record_dir"] == ""  # The default folder: the tool's own, wherever it is
    assert "ui" not in saved
    moved = tmp_path / "elsewhere"
    shutil.copytree(tmp_path / "work", moved)
    assert window._load_profile(str(moved / "project" / "daplink-project.json"))
    qtbot.waitUntil(lambda: idle(window) and window._image is not None, timeout=8000)
    assert Path(window.program.path()) == moved / "project" / "build" / "app.bin"
    assert Path(window.rtt.elf.text()) == moved / "shared" / "app.elf"
    assert Path(window.rtt.record_dir.text()) == rtt_log_dir


def test_local_settings_follow_the_tool_folder(qtbot, qapp, tmp_path, monkeypatch):
    def tool_at(root: Path) -> None:
        monkeypatch.setattr("daplink_tools.paths.tool_root", lambda: root)
        monkeypatch.setattr("daplink_tools.ui.main_window.tool_root", lambda: root)

    root = tmp_path / "tool"
    tool_at(root)
    firmware = root / "fw" / "app.bin"
    firmware.parent.mkdir(parents=True)
    firmware.write_bytes(b"\x01\x02")
    first = MainWindow(demo=True, settings_path=str(root / "settings.local.json"))
    qtbot.addWidget(first)
    qtbot.waitUntil(lambda: idle(first), timeout=15000)
    choose(qtbot, first, firmware)
    first.serial.record_dir.setText(str(root / "logs" / "serial"))
    first.close()
    saved = json.loads((root / "settings.local.json").read_text(encoding="utf-8"))
    assert saved["program"]["path"] == "fw/app.bin" and saved["ui"]["recent"] == ["fw/app.bin"]
    assert saved["serial"]["record_dir"] == "logs/serial"
    assert saved["rtt"]["record_dir"] == "" and saved["ui"]["backup_folder"] == ""
    assert saved["ui"]["watch"]["record_dir"] == "" and saved["ui"]["diagnostics"]["snapshot_dir"] == ""
    assert saved["ui"]["flows"]["report_dir"] == ""
    moved = tmp_path / "copy"  # Another place or computer
    shutil.copytree(root, moved)
    tool_at(moved)
    second = MainWindow(demo=True, settings_path=str(moved / "settings.local.json"))
    qtbot.addWidget(second)
    try:
        assert Path(second.program.path()) == moved / "fw" / "app.bin"
        assert [Path(item) for item in second._recent] == [moved / "fw" / "app.bin"]
        assert Path(second.serial.record_dir.text()) == moved / "logs" / "serial"
        assert Path(second.program.flows.report_dir) == moved / "reports"
    finally:
        qtbot.waitUntil(lambda: idle(second), timeout=15000)
        second.close()


def test_pages_render_and_keep_the_flash_action_visible(qtbot, window, tmp_path):
    window.resize(1280, 900)
    for index in range(len(PAGES)):
        window._navigate(index)
        qtbot.waitUntil(lambda i=index: window.pages.currentIndex() == i)
    window._navigate(0)
    assert window.program.program_button.isVisible()
    assert window.grab().save(str(tmp_path / "window.png"))


def test_worker_crash_clears_connection_and_can_restart(qtbot, window):
    connect(qtbot, window)
    window.client.process.kill()  # Demo backend only.
    qtbot.waitUntil(lambda: not window.client.ready and not window.connected, timeout=10000)
    assert not window.memory.read_button.isEnabled()
    assert window.restart_button.isVisible() and window.restart_button.isEnabled()
    assert window.connection.state.full_text() == "后端已停止"
    click(qtbot, window.restart_button)
    qtbot.waitUntil(lambda: idle(window) and window.connection.probe_count() == 2, timeout=15000)
    connect(qtbot, window)
    assert window.device.views.currentIndex() == 1


def test_settings_popover_and_console_do_not_change_configuration(qtbot, window):
    config = window.connection.raw_config()
    click(qtbot, window.connection.settings_button)
    qtbot.waitUntil(window.connection.popover.isVisible)
    assert window.connection.raw_config() == config
    window.connection.popover.hide()
    assert window.console_panel.isHidden()
    click(qtbot, window.log_button)
    assert not window.console_panel.isHidden()
    click(qtbot, window.log_button)
    assert window.console_panel.isHidden()
    window._append_log("ERROR", "需要用户注意的错误")
    assert not window.error_badge.isHidden() and window.error_badge.text() == "1"
    window._set_console(True)
    assert window.error_badge.isHidden()


def test_theme_switch_restyles_the_window(qtbot, qapp, window):
    window._set_theme("dark")
    assert theme.current().name == "dark"
    assert theme.DARK.window in qapp.styleSheet()
    assert [action.isChecked() for action in window.theme_actions.actions()] == [False, False, True]
    window._set_theme("light")
    assert theme.current().name == "light"
    assert theme.LIGHT.window in qapp.styleSheet()


def test_cancel_while_connecting_skips_the_operation(qtbot, window, tmp_path):
    firmware = tmp_path / "app.bin"
    firmware.write_bytes(b"\x01" * 16)
    choose(qtbot, window, firmware)
    window._flash()
    window._cancel()
    qtbot.waitUntil(lambda: idle(window) and not window.program.result.isHidden(), timeout=10000)
    assert window.program.result.level == "warning"
    assert "已取消" in window.program.result.text()
    assert "→ prepare" not in log(window) and "→ execute" not in log(window)


def test_missing_preferred_probe_does_not_fall_back_to_another_probe(window):
    window.connection.apply_config({"probe_id": "EXPECTED-A"})
    assert window.connection.probe.currentIndex() == -1  # Loading a profile must clear a different selection.
    window.connection.set_discovery({"probes": [{"id": "OTHER-B", "description": "Other probe"}]})
    assert window.connection.probe.currentIndex() == -1
    assert window.connection.raw_config()["probe_id"] == "EXPECTED-A"
    with pytest.raises(ToolError, match="EXPECTED-A"):
        window.connection.config()
    window.connection.probe.setCurrentIndex(0)  # An explicit selection authorizes a different probe.
    assert window.connection.config().probe_id == "OTHER-B"
    window.connection.set_discovery(
        {
            "probes": [
                {"id": "EXPECTED-A", "description": "Previous probe"},
                {"id": "OTHER-B", "description": "Other probe"},
            ]
        }
    )
    assert window.connection.config().probe_id == "OTHER-B"


def test_auto_flash_stops_when_discovery_cannot_find_the_preferred_probe(
    qtbot, window, tmp_path, monkeypatch
):
    firmware = tmp_path / "app.bin"
    firmware.write_bytes(b"ABCD")
    choose(qtbot, window, firmware)
    window.connection.apply_config({"probe_id": "EXPECTED-A"})
    window.connection.set_discovery({"probes": []})
    commands = []
    monkeypatch.setattr(
        window.client, "submit", lambda command, params: commands.append((command, params)) or True
    )
    try:
        window._flash()
        assert [command for command, _ in commands] == ["discover"]
        window._on_discover({"probes": [{"id": "OTHER-B", "description": "Other probe"}], "targets": []})
        assert [command for command, _ in commands] == ["discover"]
        assert window._flow is None
        assert window.program.result.level == "error"
        assert "EXPECTED-A" in window.program.result.text()
    finally:
        if window._flow is not None:
            window._finish()


@pytest.mark.parametrize(
    "state,level,text",
    [
        ("RUNNING", "success", "已复位运行"),
        ("SLEEPING", "success", "目标处于睡眠"),
        ("HALTED", "warning", "目标已暂停"),
        ("RESET", "warning", "复位状态"),
        ("LOCKUP", "warning", "目标锁死"),
        ("", "warning", "状态未确认"),
    ],
)
def test_flash_result_reports_the_returned_target_state(qtbot, window, state, level, text):
    connect(qtbot, window)
    window._plan = {
        "kind": "program",
        "name": "app.bin",
        "size": 4,
        "segments": [{"address": 0, "length": 4}],
        "run_after": True,
    }
    assert window._start_flow("program", "program") is not None
    window._on_execute({"verified": True, "state": state})
    assert window.program.result.level == level
    assert text in window.program.result.text()
    if state not in {"RUNNING", "SLEEPING"}:
        assert "已复位运行" not in window.program.result.text()


def test_reset_communication_warning_preserves_the_backend_message(qtbot, window):
    connect(qtbot, window)
    window._plan = {
        "kind": "program",
        "name": "app.bin",
        "size": 4,
        "segments": [{"address": 0, "length": 4}],
        "run_after": True,
    }
    assert window._start_flow("program", "program") is not None
    window._on_execute(
        {"verified": True, "state": "HALTED", "warning": True, "message": "写入校验通过，但复位通信失败"}
    )
    assert window.program.result.level == "warning"
    assert "复位通信失败" in window.program.result.text()
    assert "状态待确认" in window.connection.state.full_text()


def test_device_page_connects_and_controls_the_target(qtbot, window):
    window._navigate(PAGES.index("device"))
    click(qtbot, window.device.connect_button)
    qtbot.waitUntil(lambda: idle(window) and window.connected, timeout=10000)
    assert window.device.views.currentIndex() == 1
    assert window.device.regions.rowCount() == 3
    halt, resume = window.device.controls[2], window.device.controls[3]
    click(qtbot, halt)
    qtbot.waitUntil(lambda: idle(window) and "已暂停" in window.connection.state.full_text(), timeout=10000)
    click(qtbot, resume)
    qtbot.waitUntil(lambda: idle(window) and "运行中" in window.connection.state.full_text(), timeout=10000)
    click(qtbot, window.connection.connect_button)  # Now reads 断开
    qtbot.waitUntil(lambda: idle(window) and not window.connected, timeout=10000)
    assert window.device.views.currentIndex() == 0


def test_f5_flashes_from_any_page(qtbot, window, tmp_path):
    firmware = tmp_path / "app.bin"
    firmware.write_bytes(b"\x07" * 32)
    choose(qtbot, window, firmware)
    window._navigate(1)
    window._flash_shortcut()
    assert window.pages.currentIndex() == 0
    assert window.program.status.currentIndex() == 1  # Progress shows above the button...
    assert window.task_progress.isHidden()  # ...so the status bar does not repeat it.
    window._navigate(2)
    assert window.task_progress.isVisible() and window.task_cancel.isVisible()
    qtbot.waitUntil(lambda: idle(window) and window.program.result.level == "success", timeout=10000)
    assert window.task_progress.isHidden()


def test_flash_action_stays_on_screen_in_a_small_window_with_the_console_open(qtbot, window, tmp_path):
    window.resize(window.minimumSize())
    firmware = tmp_path / "application.bin"
    firmware.write_bytes(b"\x01" * 16)
    choose(qtbot, window, firmware)
    window._set_console(True)
    qtbot.waitUntil(lambda: not window.console_panel.isHidden())
    area = window.centralWidget()
    button = window.program.program_button
    assert button.isVisible()
    assert area.rect().contains(button.mapTo(area, button.rect().center()))
    assert area.rect().contains(button.mapTo(area, QPoint(button.width() - 1, button.height() - 1)))


def test_a_stack_is_as_tall_as_the_page_on_show(qtbot):
    holder = QWidget()
    layout = QVBoxLayout(holder)
    stack = AutoStack()
    layout.addWidget(stack)
    layout.addStretch(1)
    stack.addWidget(label("连接后可以查看芯片信息与内存布局。" * 2, wrap=True))  # Wraps: height for width.
    tall = QWidget()
    tall_layout = QVBoxLayout(tall)
    tall_layout.addWidget(label("内存布局", wrap=True))
    tall_layout.addSpacing(500)  # Hidden, it must not stretch the short page on show.
    stack.addWidget(tall)
    qtbot.addWidget(holder)
    holder.resize(480, 800)
    holder.show()
    qtbot.waitUntil(lambda: 0 < stack.height() < 200)
    stack.setCurrentIndex(1)
    qtbot.waitUntil(lambda: stack.height() >= 500)
    stack.setCurrentIndex(0)
    qtbot.waitUntil(lambda: stack.height() < 200)
