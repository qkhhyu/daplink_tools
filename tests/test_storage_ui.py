"""Backup, compare and several-image flows in the window, on the simulated worker (docs/storage-api.md)."""

import json
from pathlib import Path

import pytest
from PySide6.QtCore import QMimeData, QStandardPaths, Qt, QUrl
from PySide6.QtGui import QColor, QDragEnterEvent, QDropEvent, QPalette
from PySide6.QtWidgets import QFileDialog, QStyleOptionViewItem

from daplink_tools.backends.demo import DEMO_SETTINGS, DEMO_SETTINGS_ADDRESS
from daplink_tools.core.hexfile import format_hex
from daplink_tools.core.models import Segment
from daplink_tools.settings import save_profile
from daplink_tools.ui import theme
from daplink_tools.ui.backup_page import DATA_FORMATS, LIST_STATES, STATE_COLUMN, BackupListModel
from daplink_tools.ui.main_window import NAVIGATION, PAGES, MainWindow
from daplink_tools.ui.pages import PlanDialog
from daplink_tools.ui.widgets import Banner

UICR = 0x00FFD000
BACKUP, COMPARE = PAGES.index("backup"), PAGES.index("compare")
STORAGE = {"backup", "restore", "compare", "multi_image"}


def idle(window) -> bool:
    return window.client.ready and not window.client.busy and window._flow is None


def settled(window) -> bool:
    """No worker command and no file work queued, so lists and checks are final."""
    return idle(window) and not window.storage.busy and not window.comparer.busy


@pytest.fixture
def window(qtbot, qapp, tmp_path):
    QStandardPaths.setTestModeEnabled(True)
    qapp.setStyle("Fusion")
    widget = MainWindow(demo=True, settings_path=str(tmp_path / "settings.local.json"))
    widget.show()
    qtbot.addWidget(widget)
    qtbot.waitUntil(lambda: idle(widget) and widget.connection.probe_count() == 2, timeout=15000)
    yield widget
    # pytest-qt has closed the window by now, so the worker is no longer ready.
    qtbot.waitUntil(
        lambda: not widget.client.busy and widget._flow is None and not widget.storage.busy, timeout=10000
    )
    widget.close()


def click(qtbot, widget):
    qtbot.mouseClick(widget, Qt.MouseButton.LeftButton)


def connect(qtbot, window):
    click(qtbot, window.connection.connect_button)
    qtbot.waitUntil(lambda: idle(window) and window.connected, timeout=10000)


def finished(qtbot, window, banner: Banner) -> None:
    qtbot.waitUntil(lambda: settled(window) and not banner.isHidden(), timeout=10000)


def write(qtbot, window, address: int, data: str) -> None:
    """Change the simulated chip through the memory page, confirming the plan."""
    window.confirm_plan = lambda plan: True
    page = window.memory
    page.write_address.setText(hex(address))
    page.source.setCurrentIndex(0)
    page.data.setPlainText(data)
    page.clear_banner()
    window._write()
    finished(qtbot, window, page.banner)
    assert page.banner.level == "success", page.banner.text()


def back_up(qtbot, window, *ranges, regions=(), note="", data_format="ihex") -> dict:
    """Back up the ranges (and whole regions, by name); returns the new backup once it is checked."""
    window._navigate(BACKUP)
    page = window.backup
    qtbot.waitUntil(lambda: settled(window), timeout=10000)
    for box, region in page._region_checks:
        box.setChecked(region["name"] in regions)
    page.custom.clear()
    for address, length in ranges:
        page.custom.add_row(hex(address), hex(length))
    page.note.setText(note)
    click(qtbot, page.format.buttons[DATA_FORMATS.index(data_format)])
    before = len(page.model.entries)
    page.clear_banner()
    click(qtbot, page.backup_button)
    finished(qtbot, window, page.banner)
    assert page.banner.level == "success", page.banner.text()
    qtbot.waitUntil(
        lambda: settled(window) and len(page.model.entries) == before + 1 and page.loaded() is not None,
        timeout=10000,
    )
    assert page.loaded()["path"] == page.selected_path()
    return page.loaded()


def compared(qtbot, window):
    qtbot.waitUntil(lambda: settled(window) and window.compare.result() is not None, timeout=10000)
    return window.compare.result()


def test_the_storage_pages_sit_between_erase_and_device(window):
    assert PAGES == ("program", "memory", "erase", "backup", "compare", "device", "rtt", "watch")
    assert [text for text, _ in NAVIGATION] == ["烧录", "内存", "擦除", "备份", "比对", "设备", "RTT", "变量"]
    assert window.pages.widget(BACKUP) is window.backup and window.pages.widget(COMPARE) is window.compare


def test_a_page_saved_by_index_before_the_storage_pages_opens_the_same_page(qtbot, qapp, tmp_path):
    settings = tmp_path / "old.json"
    settings.write_text(json.dumps({"version": 1, "ui": {"page": 3}}), encoding="utf-8")  # 3 was 设备.
    window = MainWindow(demo=True, settings_path=str(settings))
    qtbot.addWidget(window)
    try:
        assert window._current_page() == "device"
        window._navigate(COMPARE)
        assert window._settings_data()["ui"]["page"] == "compare"
    finally:
        qtbot.waitUntil(lambda: settled(window), timeout=15000)
        window.close()


def test_a_backup_is_written_listed_checked_and_restored(qtbot, window, backup_dir, monkeypatch):
    connect(qtbot, window)
    assert STORAGE <= set(window._device["capabilities"])
    loaded = back_up(qtbot, window, (DEMO_SETTINGS_ADDRESS, 64), note="升级前")
    name = loaded["name"]
    assert name.startswith("nrf54l-0x0017C000-") and loaded["note"] == "升级前"
    assert sorted(path.name for path in backup_dir.iterdir()) == [f"{name}.backup.json", f"{name}.hex"]
    assert window.backup.model.entries[0]["state"] == "ok"
    assert "完整性校验通过" in window.backup.check.text()
    assert window.backup.restore_button.isEnabled() and window.backup.compare_button.isEnabled()

    write(qtbot, window, DEMO_SETTINGS_ADDRESS + 8, "00 11 22 33")
    plans = []
    monkeypatch.setattr(window, "confirm_plan", lambda plan: plans.append(plan) or True)
    window._navigate(BACKUP)  # Lists the folder again and checks the selected backup again.
    qtbot.waitUntil(lambda: settled(window) and window.backup.loaded() is not None, timeout=10000)
    window.backup.clear_banner()
    click(qtbot, window.backup.restore_button)
    finished(qtbot, window, window.backup.banner)
    assert window.backup.banner.level == "success", window.backup.banner.text()
    assert window.backup.banner.title.text() == "恢复完成，校验通过"
    # By default the target is reset, so the firmware starts again on the restored data.
    assert "已复位运行" in window.backup.banner.text()
    assert [plan["kind"] for plan in plans] == ["restore"] and plans[0]["warnings"] == []
    assert plans[0]["run_after"] is True and plans[0]["format"] == "ihex"
    assert [(item["address"], item["length"]) for item in plans[0]["segments"]] == [
        (DEMO_SETTINGS_ADDRESS, 64)
    ]

    click(qtbot, window.backup.compare_button)  # The backup against the chip, on the compare page.
    result = compared(qtbot, window)
    assert result.equal and window._current_page() == "compare"
    assert (window.compare.left.kind(), window.compare.right.kind()) == ("backup", "chip")
    assert bytes(window.compare.hex_model.right[:16]) == DEMO_SETTINGS[:16]


def test_a_backup_of_another_target_is_pointed_out_before_restoring(qtbot, window, monkeypatch):
    connect(qtbot, window)
    path = Path(back_up(qtbot, window, (DEMO_SETTINGS_ADDRESS, 16))["path"])
    metadata = json.loads(path.read_text(encoding="utf-8"))
    metadata["target"]["id"] = "nrf54lm20"
    path.write_bytes(json.dumps(metadata, ensure_ascii=False, indent=2).encode("utf-8"))
    window._scan_backups(select=str(path))
    qtbot.waitUntil(lambda: settled(window) and window.backup.loaded() is not None, timeout=10000)
    plans = []
    monkeypatch.setattr(window, "confirm_plan", lambda plan: plans.append(plan) and False)
    click(qtbot, window.backup.restore_button)
    qtbot.waitUntil(lambda: settled(window) and bool(plans), timeout=10000)
    plan = plans[0]
    assert [warning["code"] for warning in plan["warnings"]] == ["TARGET_MISMATCH"]
    assert "nrf54lm20" in dict((key, value) for key, value, _ in PlanDialog.rows(plan))["来源"]
    dialog = PlanDialog(plan, window._device, True, window)
    try:
        titles = [banner.title.text() for banner in dialog.findChildren(Banner) if not banner.isHidden()]
        assert titles[0] == "备份来自其它目标" and "芯片上这些范围的当前内容将被备份覆盖" in titles
        assert dialog.confirm_button.text() == "确认恢复" and dialog.cancel_button.isDefault()
    finally:
        dialog.deleteLater()
    assert "已放弃操作，没有写入或擦除任何数据" in window.console.toPlainText()


def test_configuration_ranges_are_backed_up_but_never_restored(qtbot, window):
    connect(qtbot, window)
    loaded = back_up(qtbot, window, (DEMO_SETTINGS_ADDRESS, 32), (UICR, 16))
    assert [(item["region"], item["config"]) for item in loaded["ranges"]] == [
        ("RRAM", False),
        ("UICR", True),
    ]
    checks = window.backup._range_checks
    assert [(box.isChecked(), box.isEnabled()) for box, _ in checks] == [(True, True), (False, False)]
    assert window.backup.restore_params()["ranges"] == [0]
    checks[0][0].setChecked(False)
    assert not window.backup.restore_button.isEnabled()


def test_a_changed_backup_is_flagged_and_cannot_be_restored(qtbot, window):
    connect(qtbot, window)
    loaded = back_up(qtbot, window, (DEMO_SETTINGS_ADDRESS, 16))
    data = Path(loaded["data_path"])
    data.write_bytes(data.read_bytes().replace(b"53", b"54", 1))  # The first byte, "S", becomes "T".
    window._scan_backups()
    qtbot.waitUntil(lambda: settled(window), timeout=10000)
    page = window.backup
    assert page.model.entries[0]["state"] == "modified"
    assert page.model.data(page.model.index(0, STATE_COLUMN)) == LIST_STATES["modified"][0]
    assert page.selected_path() == loaded["path"] and page.loaded() is None
    assert page.check.property("role") == "danger" and "SHA256" in page.check.text()
    assert not page.restore_button.isEnabled() and not page.compare_button.isEnabled()


def test_a_backup_can_be_kept_as_bin_files_and_restored_from_them(qtbot, window, backup_dir, monkeypatch):
    connect(qtbot, window)
    loaded = back_up(qtbot, window, (DEMO_SETTINGS_ADDRESS, 64), (UICR, 16), data_format="bin")
    page, name = window.backup, loaded["name"]
    assert sorted(path.name for path in backup_dir.iterdir()) == [
        f"{name}-0x0017C000.bin",
        f"{name}-0x00FFD000.bin",
        f"{name}.backup.json",
    ]
    assert (backup_dir / f"{name}-0x0017C000.bin").read_bytes() == DEMO_SETTINGS
    assert "2 个 BIN 文件和描述文件" in page.banner.text()
    assert "保存为 2 个 BIN 文件" in page.plan.text() and ".bin" in page.format_hint.text()
    format_column = BackupListModel.HEADERS.index("格式")
    assert page.model.data(page.model.index(0, format_column)) == "BIN × 2"
    assert "2 个 BIN 文件，每段一个" in page.detail_info.text()
    assert "2 个 BIN 文件的大小和 SHA256" in page.check.text()

    write(qtbot, window, DEMO_SETTINGS_ADDRESS, "00 " * 8)
    plans = []
    monkeypatch.setattr(window, "confirm_plan", lambda plan: plans.append(plan) or True)
    window._navigate(BACKUP)
    qtbot.waitUntil(lambda: settled(window) and page.loaded() is not None, timeout=10000)
    page.clear_banner()
    click(qtbot, page.restore_button)  # The UICR range is configuration: only the RRAM file is written.
    finished(qtbot, window, page.banner)
    assert page.banner.level == "success", page.banner.text()
    rows = {key: value for key, value, _ in PlanDialog.rows(plans[0])}
    assert " · BIN · " in rows["备份"] and rows["各段 SHA256"].startswith("0x0017C000  ")
    click(qtbot, page.compare_button)
    assert compared(qtbot, window).equal


def test_a_restore_can_leave_the_target_halted(qtbot, window, monkeypatch):
    connect(qtbot, window)
    back_up(qtbot, window, (DEMO_SETTINGS_ADDRESS, 16))
    page = window.backup
    assert page.run_after.isChecked()
    page.run_after.setChecked(False)
    plans = []
    monkeypatch.setattr(window, "confirm_plan", lambda plan: plans.append(plan) or True)
    page.clear_banner()
    click(qtbot, page.restore_button)
    finished(qtbot, window, page.banner)
    assert plans[0]["run_after"] is False
    assert {key: value for key, value, _ in PlanDialog.rows(plans[0])}["完成后"] == "目标保持暂停"
    assert page.banner.level == "success" and "目标保持暂停" in page.banner.text()
    assert window._profile_data()["backup"]["run_after"] is False


def test_the_backup_format_and_restore_choice_are_remembered(window):
    page = window.backup
    page.apply_config({"format": "bin", "run_after": False, "halt": False})
    assert page.data_format() == "bin" and not page.run_after.isChecked() and not page.halt.isChecked()
    assert window._profile_data()["backup"]["format"] == "bin"
    page.apply_config({"format": "srec"})  # Unknown, or saved before formats: HEX and reset, as new.
    assert page.data_format() == "ihex" and page.run_after.isChecked() and page.halt.isChecked()


def test_a_selected_backup_keeps_its_state_colour(qtbot, window):
    connect(qtbot, window)
    back_up(qtbot, window, (DEMO_SETTINGS_ADDRESS, 16))
    page = window.backup
    assert page.table.selectionModel().isRowSelected(0)
    option = QStyleOptionViewItem()
    page.table.itemDelegate().initStyleOption(option, page.model.index(0, STATE_COLUMN))
    # The style sheet paints selected text in the plain text colour; the state keeps its own.
    assert option.palette.color(QPalette.ColorRole.HighlightedText) == QColor(theme.current().success)


def test_backups_need_a_range_and_stay_in_flash(qtbot, window):
    window._navigate(BACKUP)
    page = window.backup
    assert not page._region_checks  # Not connected yet, so no memory map.
    page.custom.clear()
    click(qtbot, page.backup_button)
    assert page.banner.level == "error" and "请勾选" in page.banner.text()
    page.custom.add_row("0x20000000", "0x100")
    page.clear_banner()
    click(qtbot, page.backup_button)  # Connects first; the memory map then refuses RAM.
    finished(qtbot, window, page.banner)
    assert page.banner.level == "error" and "只限 Flash" in page.banner.text()
    assert window.connected and not page.model.entries


def test_files_are_compared_without_the_worker(qtbot, window, tmp_path, monkeypatch):
    old, new = tmp_path / "app-v1.bin", tmp_path / "app-v2.bin"
    old.write_bytes(bytes(range(64)))
    changed = bytearray(range(64))
    changed[5], changed[40] = 0xAA, 0xBB
    new.write_bytes(bytes(changed) + b"\xff" * 16)
    window._navigate(COMPARE)
    page = window.compare
    page.left.set_file(str(old), 0xC000)
    page.right.set_file(str(new), 0xC000)
    window.client.busy = True  # The worker is busy; comparing files does not wait for it.
    window._update_enabled()
    try:
        assert page.compare_button.isEnabled()
        click(qtbot, page.compare_button)
        qtbot.waitUntil(lambda: page.result() is not None and not window.comparer.busy, timeout=10000)
    finally:
        window.client.busy = False
        window._update_enabled()
    result = page.result()
    assert (result.diff_bytes, result.run_count, page.summary.level) == (2, 2, "warning")
    assert page.stats["only_right"].text() == "16 B" and page.runs_model.rowCount() == 2
    page.runs.selectRow(1)
    assert page.hex_model.address == 0xC010 and page.hex_model.differs(1, 9)
    page.jump.setText("0xC000")
    page._jump()
    assert page.hex_model.address == 0xC000
    assert (page.hex_model.left[5], page.hex_model.right[5]) == (5, 0xAA)

    report = tmp_path / "out" / "report.txt"
    monkeypatch.setattr(QFileDialog, "getSaveFileName", lambda *args, **kwargs: (str(report), ""))
    page.clear_banner()
    click(qtbot, page.export_button)
    finished(qtbot, window, page.banner)
    assert page.banner.level == "success" and "\t0x0000C005\t" in report.read_text("utf-8")


def test_only_one_side_can_be_the_chip_and_the_sides_swap(window, tmp_path):
    page = window.compare
    assert (page.left.kind(), page.right.kind()) == ("file", "chip")
    assert not page.left.kinds.buttons[2].isEnabled()
    page.left.set_file(str(tmp_path / "a.hex"))
    page._swap()
    assert (page.left.kind(), page.right.kind()) == ("chip", "file")
    assert page.right.file.text().endswith("a.hex") and not page.right.kinds.buttons[2].isEnabled()


def test_a_failed_verification_shows_the_differences(qtbot, window, tmp_path):
    firmware = tmp_path / "app.bin"
    firmware.write_bytes(bytes(range(32)))
    window._choose_firmware(str(firmware))
    qtbot.waitUntil(lambda: window._image is not None, timeout=5000)
    program = window.program
    click(qtbot, program.program_button)
    qtbot.waitUntil(lambda: idle(window) and not program.result.isHidden(), timeout=10000)
    assert program.result.level == "success", program.result.text()
    write(qtbot, window, 0x10, "EE")
    window._navigate(0)
    program.clear_banner()
    click(qtbot, program.verify_button)
    qtbot.waitUntil(lambda: idle(window) and not program.result.isHidden(), timeout=10000)
    banner = program.result
    assert banner.level == "error" and "0x00000010" in banner.text()
    assert banner.action_button.isVisible() and banner.action_button.text() == "查看差异"
    click(qtbot, banner.action_button)
    result = compared(qtbot, window)
    assert window._current_page() == "compare"
    assert (window.compare.left.kind(), window.compare.right.kind()) == ("file", "chip")
    assert result.diff_bytes == 1 and result.summary()["first_difference"] == 0x10


def test_several_images_are_listed_checked_for_overlaps_and_flashed(qtbot, window, tmp_path):
    boot = tmp_path / "boot.hex"
    boot.write_bytes(format_hex([Segment(0, b"\x01" * 0x2000)]))
    app = tmp_path / "app.bin"
    app.write_bytes(b"\x02" * 0x1000)
    window._choose_images([str(boot), str(app)])
    program = window.program
    assert program.multiple() and program.heads.currentIndex() == 1
    assert program.detail.currentIndex() == 1  # A BIN starts without an address.
    assert "app.bin 的写入地址" in program.image_error.text() and not program.program_button.isEnabled()

    program._image_rows[1]["base"].setText("0x1000")
    qtbot.waitUntil(lambda: window._image is not None, timeout=5000)
    overlap = {"address": 0x1000, "length": 0x1000, "images": [0, 1], "identical": False}
    assert window._image["overlaps"] == [overlap]
    assert not program.overlap_note.isHidden() and not program.program_button.isEnabled()
    assert "重叠" in program.hint.text()

    program._image_rows[1]["base"].setText("0x4000")
    qtbot.waitUntil(lambda: window._image is not None and not window._image["overlaps"], timeout=5000)
    assert program.overlap_note.isHidden() and program.program_button.isEnabled()
    assert program.params()["images"] == [{"path": str(boot)}, {"path": str(app), "base_address": 0x4000}]
    click(qtbot, program.program_button)
    qtbot.waitUntil(lambda: idle(window) and not program.result.isHidden(), timeout=10000)
    assert program.result.level == "success", program.result.text()
    assert "boot.hex 等 2 个镜像" in program.result.text()
    assert program.images_state.text().startswith("已于")

    program.clear_banner()
    click(qtbot, program.verify_button)
    qtbot.waitUntil(lambda: idle(window) and not program.result.isHidden(), timeout=10000)
    assert program.result.title.text() == "校验通过"
    program.image_removed.emit(0)
    assert not program.multiple() and program.path() == str(app) and program.heads.currentIndex() == 0
    assert program.base.text() == "0x4000"


def test_several_images_are_kept_in_a_project_file(qtbot, window, tmp_path):
    files = [tmp_path / "a.hex", tmp_path / "b.bin"]
    files[0].write_bytes(format_hex([Segment(0, b"\x01" * 16)]))
    files[1].write_bytes(b"\x02" * 16)
    window._choose_images([str(path) for path in files])
    window.program._image_rows[1]["base"].setText("0x2000")
    path = tmp_path / "project.json"
    save_profile(str(path), window._profile_data())
    saved = json.loads(path.read_text(encoding="utf-8"))
    assert saved["program"]["path"] == str(files[0])
    assert saved["program"]["extra_images"] == [{"path": str(files[1]), "base_address": "0x2000"}]
    window._set_images([])
    assert window._load_profile(str(path))
    assert window.program.paths() == [str(path) for path in files]
    assert window.program.image_entries()[1]["base"] == "0x2000"
    qtbot.waitUntil(lambda: window._image is not None, timeout=5000)

    del saved["program"]["extra_images"], saved["backup"]  # Saved before backups and several images.
    path.write_text(json.dumps(saved), encoding="utf-8")
    assert window._load_profile(str(path))
    assert window.program.paths() == [str(files[0])] and not window.program.multiple()
    qtbot.waitUntil(lambda: window._image is not None, timeout=5000)


def test_dropping_several_files_selects_them_together(qtbot, window, tmp_path):
    files = [tmp_path / "boot.hex", tmp_path / "app.hex"]
    files[0].write_bytes(format_hex([Segment(0, b"\x01" * 16)]))
    files[1].write_bytes(format_hex([Segment(0x1000, b"\x02" * 16)]))
    mime = QMimeData()
    mime.setUrls([QUrl.fromLocalFile(str(path)) for path in files])
    point = window.rect().center()
    buttons, keys = Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier
    enter = QDragEnterEvent(point, Qt.DropAction.CopyAction, mime, buttons, keys)
    window.dragEnterEvent(enter)
    assert enter.isAccepted()
    window.dropEvent(QDropEvent(point.toPointF(), Qt.DropAction.CopyAction, mime, buttons, keys))
    qtbot.waitUntil(lambda: window._image is not None, timeout=5000)
    assert window.program.paths() == [str(path) for path in files] and window._image["size"] == 32


def test_files_dropped_on_the_storage_pages_are_not_taken_as_firmware(window, tmp_path):
    firmware = tmp_path / "app.hex"
    firmware.write_bytes(format_hex([Segment(0, b"\x01" * 16)]))
    mime = QMimeData()
    mime.setUrls([QUrl.fromLocalFile(str(firmware))])
    window._navigate(COMPARE)
    enter = QDragEnterEvent(
        window.rect().center(),
        Qt.DropAction.CopyAction,
        mime,
        Qt.MouseButton.LeftButton,
        Qt.KeyboardModifier.NoModifier,
    )
    window.dragEnterEvent(enter)
    assert not enter.isAccepted() and not window.program.path()


def test_entries_follow_the_capabilities_of_the_connected_backend(qtbot, window):
    connect(qtbot, window)
    window._device["capabilities"] = [c for c in window._device["capabilities"] if c not in STORAGE]
    window._update_enabled()
    assert not window.backup.backup_button.isEnabled() and not window.program.add_button.isEnabled()
    assert not window.compare.compare_button.isEnabled()  # B is the chip.
    window.compare.right.set_kind("file")
    assert window.compare.compare_button.isEnabled()  # Files are compared without the backend.


def test_difference_runs_are_fetched_a_page_at_a_time(qapp, tmp_path):
    from daplink_tools.core.compare import compare, file_source
    from daplink_tools.ui.compare_page import CACHED_PAGES, RunsModel

    left, right = tmp_path / "a.bin", tmp_path / "b.bin"
    left.write_bytes(bytes(20000))
    right.write_bytes(bytes(1 - i % 2 for i in range(20000)))  # Every other byte differs: 10,000 runs.
    model = RunsModel()
    model.set_result(compare(file_source(str(left), 0), file_source(str(right), 0), merge_gap=0))
    assert model.rowCount() == 10000
    for row in range(0, 10000, 997):
        assert model.data(model.index(row, 1)) == f"0x{row * 2:08X}"
    assert len(model._pages) == CACHED_PAGES  # Ten pages were read; only the latest are kept.
