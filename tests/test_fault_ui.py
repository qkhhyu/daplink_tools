"""Diagnostics page on its own, and wired into the main window with the demo worker (docs/fault-api.md)."""

import json
import shutil
from pathlib import Path

import pytest
from PySide6.QtCore import QMimeData, QPoint, QStandardPaths, Qt, QUrl
from PySide6.QtGui import QDragEnterEvent, QShortcut
from PySide6.QtWidgets import QLabel

from daplink_tools.core.elf import load_elf
from daplink_tools.core.fault import analyse, bit_text, load_snapshot, place_text, report_text, save_snapshot
from daplink_tools.core.models import ToolError
from daplink_tools.core.svd import builtin_zip
from daplink_tools.ui import main_window as window_module
from daplink_tools.ui import theme
from daplink_tools.ui.diagnostics_page import ACCESS, REGISTER, RESET, VALUE, DiagnosticsPage
from daplink_tools.ui.main_window import NAVIGATION, PAGES, MainWindow

ROOT = Path(__file__).resolve().parents[1]
SAMPLE_ELF = ROOT / "examples" / "sample-firmware" / "sample.elf"
SAMPLE_SVD = ROOT / "examples" / "sample-device.svd"
EXAMPLE = json.loads((ROOT / "examples" / "fault-api.json").read_text(encoding="utf-8"))
USAGE_FAULT = EXAMPLE["core_snapshot"]["scenarios"]["usage_fault"]["snapshot"]
DIAGNOSTICS = PAGES.index("diagnostics")
RXDATA = 0x40020518  # UART0.RXDATA: read-only, cleared by reading (readAction).


@pytest.fixture
def page(qtbot, qapp):
    QStandardPaths.setTestModeEnabled(True)
    qapp.setStyle("Fusion")
    theme.apply(qapp, theme.LIGHT)
    widget = DiagnosticsPage()
    widget.resize(1400, 900)
    widget.show()
    qtbot.addWidget(widget)
    yield widget
    widget.wait(5000)


def with_elf(qtbot, page, path=SAMPLE_ELF) -> None:
    page.set_elf(str(path))
    qtbot.waitUntil(lambda: page.elf is not None and page._elf_note == "", timeout=15000)


def analysed(qtbot, page) -> dict:
    qtbot.waitUntil(lambda: page.report is not None, timeout=15000)
    return page.report


def saved(folder: Path, snapshot=USAGE_FAULT, elf=None) -> Path:
    return save_snapshot(folder / "fault.snapshot.json", snapshot, elf)


def with_svd(qtbot, page, peripheral: str = "") -> None:
    if page.svd is None:
        page.load_svd({"source": "file", "path": str(SAMPLE_SVD)})
        qtbot.waitUntil(lambda: page.svd is not None and page._expanded is not None, timeout=15000)
    if peripheral:
        page.select_peripheral(peripheral)
        qtbot.waitUntil(lambda: page.peripheral() == peripheral and page._expanded is not None, timeout=15000)


def registers(page) -> dict:
    tree = page.registers
    return {
        tree.topLevelItem(i).text(REGISTER): tree.topLevelItem(i) for i in range(tree.topLevelItemCount())
    }


def texts(box) -> list[str]:
    return [box.itemAt(i).widget().text() for i in range(box.count()) if box.itemAt(i).widget() is not None]


# --- faults -------------------------------------------------------------------------------------------------


def test_an_opened_snapshot_is_analysed_with_the_elf(qtbot, page, tmp_path):
    path = saved(tmp_path, elf=load_elf(SAMPLE_ELF))
    with_elf(qtbot, page)
    page.open_snapshot(str(path))
    report = analysed(qtbot, page)
    assert report == analyse(load_snapshot(path), load_elf(SAMPLE_ELF))
    assert page.state_title.text() == "发现故障" and "UsageFault：整数除以零" in page.state_detail.text()
    assert page.kind_pill.text() == "故障" and page.report_title.text() == "UsageFault：整数除以零"
    assert page.facts["exception"].text() == "6 · UsageFault"
    assert page.facts["location"].text() == place_text(report["location"])
    assert "scale" in page.facts["location"].text() and "sample.c:73" in page.facts["location"].text()
    assert page.facts["instruction"].text().startswith("sdiv r0, r0, r1")
    assert page.empty_card.isHidden() and not page.trace_card.isHidden() and not page.frame_card.isHidden()
    # The backtrace: a row per frame, the exception across the columns, the basis folded away.
    trace = page.trace
    assert trace.topLevelItemCount() == len(report["backtrace"]["frames"]) == 7
    first = trace.topLevelItem(0)
    assert [first.text(c) for c in range(4)] == ["#0", "0x00000052", "UsageFault_Handler", "sample.c:147"]
    exception = trace.topLevelItem(1)
    assert exception.isFirstColumnSpanned() and "UsageFault" in exception.text(0)
    assert trace.topLevelItem(2).text(2) == "scale" and trace.topLevelItem(3).text(2) == "sensor_update+0x14"
    assert first.childCount() == 1 and first.child(0).text(0).startswith("依据：") and not first.isExpanded()
    page.basis_button.click()
    assert all(trace.topLevelItem(i).isExpanded() for i in range(trace.topLevelItemCount()))
    assert page.stop_label.text().startswith("停止：")
    assert texts(page.check_box)[0].startswith("sample.elf 与芯片一致")
    assert "与芯片一致" in page.elf_status.text()
    # Opened from a file: nothing to save, and the file is named.
    assert not page.save_button.isEnabled() and str(path) in page.file_status.text()
    assert page.export_button.isEnabled()


def test_without_an_elf_the_fault_registers_still_tell_the_fault(qtbot, page, tmp_path):
    page.open_snapshot(str(saved(tmp_path)))
    report = analysed(qtbot, page)
    assert report == analyse(USAGE_FAULT, None)
    assert page.elf_path() == "" and page.report_title.text() == report["title"]
    assert page.facts["instruction"].text() == "—" and "未选择 ELF" in page.elf_status.text()
    assert texts(page.check_box)[0].startswith("未加载 ELF")
    shown = [label.text() for label in page.faults_card.findChildren(QLabel)]
    assert "CFSR" in shown and "UFSR.DIVBYZERO" in shown and bit_text("UFSR.DIVBYZERO") in shown
    assert "DFSR" in shown and "调试暂停的原因，不是故障" in shown


def test_the_elf_of_the_other_pages_is_used_when_none_is_chosen(qtbot, page, tmp_path):
    elf = tmp_path / "app.elf"
    shutil.copyfile(SAMPLE_ELF, elf)
    page.set_program_file(str(tmp_path / "app.hex"))  # Not an ELF: not offered.
    page.set_rtt_elf(str(elf))
    assert page.use_rtt.isVisibleTo(page) and not page.use_program.isVisibleTo(page)
    assert not page.use_watch.isVisibleTo(page)
    page.show_snapshot(USAGE_FAULT)
    assert page.elf_path() == str(elf) and page.report_title.text() == "正在分析快照…"
    report = analysed(qtbot, page)
    assert report["location"]["function"] == "scale" and page.elf is not None
    assert not page.use_rtt.isVisibleTo(page)  # The one in use is not offered again.
    page.set_watch_elf(str(SAMPLE_ELF))
    assert page.use_watch.isVisibleTo(page)
    page.use_watch.click()
    qtbot.waitUntil(lambda: page.elf is not None and page.report is not None, timeout=15000)
    assert page.elf_path() == str(SAMPLE_ELF)
    assert page.use_rtt.isVisibleTo(page) and not page.use_watch.isVisibleTo(page)


def test_an_elf_other_than_the_recorded_one_is_pointed_out(qtbot, page, tmp_path):
    path = tmp_path / "old.snapshot.json"
    path.write_text(
        json.dumps({**USAGE_FAULT, "elf": {"name": "old.elf", "sha256": "0" * 64}}), encoding="utf-8"
    )
    with_elf(qtbot, page)
    page.open_snapshot(str(path))
    analysed(qtbot, page)
    assert any("保存快照时用的 ELF 是 old.elf" in text for text in texts(page.check_box))


def test_saving_and_exporting_a_snapshot(qtbot, page, snapshot_dir, tmp_path):
    with_elf(qtbot, page)
    page.show_snapshot(USAGE_FAULT)
    report = analysed(qtbot, page)
    assert page.save_button.isEnabled() and str(snapshot_dir) in page.save_button.toolTip()
    assert "还没有保存" in page.file_status.text()
    page.save_button.click()
    qtbot.waitUntil(lambda: page._snapshot_path != "", timeout=10000)
    path = Path(page._snapshot_path)
    assert path.parent == snapshot_dir and path.name == "snapshot-20261221-101502.snapshot.json"
    content = load_snapshot(path)
    assert content.pop("elf") == {"name": "sample.elf", "sha256": page.elf.sha256} and content == USAGE_FAULT
    assert not page.save_button.isEnabled() and page.banner.title.text() == "快照已保存"
    assert str(path) in page.file_status.text()
    # The same snapshot shown again is saved beside the first, not over it.
    page.show_snapshot(USAGE_FAULT)
    analysed(qtbot, page)
    page.save_current()
    qtbot.waitUntil(lambda: page._snapshot_path != "", timeout=10000)
    assert Path(page._snapshot_path).name == "snapshot-20261221-101502-2.snapshot.json"
    export = tmp_path / "report.txt"
    page.export_report(str(export))
    qtbot.waitUntil(export.exists, timeout=10000)
    assert export.read_text(encoding="utf-8") == report_text(report, USAGE_FAULT, "sample.elf")
    assert page.banner.title.text() == "报告已导出"


def test_a_file_that_is_not_a_snapshot_is_refused(qtbot, page, tmp_path):
    path = tmp_path / "other.json"
    path.write_text('{"format": "something-else"}', encoding="utf-8")
    page.open_snapshot(str(path))
    qtbot.waitUntil(lambda: not page.banner.isHidden(), timeout=10000)
    assert page.banner.title.text() == "无法打开快照" and "不是本工具的快照文件" in page.banner.body.text()
    assert page.snapshot is None and not page.empty_card.isHidden()


def test_snapshot_options_and_the_project_file(qtbot, page):
    assert page.snapshot_params() == {
        "halt": True,
        "keep_halted": False,
        "stack_bytes": 1024,
        "code_bytes": 32,
    }
    page.keep_halted.setChecked(True)
    page.stack_combo.setCurrentIndex(page.stack_combo.findData(4096))
    with_elf(qtbot, page)
    with_svd(qtbot, page)
    data = page.config_data()
    assert data == {
        "elf": str(SAMPLE_ELF),
        "svd": {"source": "file", "path": str(SAMPLE_SVD)},
        "keep_halted": True,
        "stack_bytes": 4096,
    }
    other = DiagnosticsPage()
    qtbot.addWidget(other)
    other.apply_config(data)
    qtbot.waitUntil(lambda: other.elf is not None and other.svd is not None, timeout=15000)
    assert other.config_data() == data
    other.apply_config(
        {"stack_bytes": 999, "keep_halted": "yes", "svd": {"source": "web"}}
    )  # Not ours: kept.
    assert other.config_data() == {**data, "stack_bytes": 1024}
    other.apply_config(None)
    assert other.config_data() == {**data, "stack_bytes": 1024}
    other.wait(5000)


def test_a_narrow_page_folds_the_panel_away(qtbot, page):
    assert page.panel.isVisible() and page.panel_button.isChecked()
    page.resize(1000, 800)
    qtbot.waitUntil(lambda: page.panel.isHidden())
    assert not page.panel_button.isChecked() and page.view_data()["panel"] is True
    page.resize(1400, 900)
    qtbot.waitUntil(lambda: page.panel.isVisible())
    page.panel_button.click()  # Folded by hand: it stays folded.
    assert page.panel.isHidden() and page.view_data()["panel"] is False


def test_files_dropped_on_the_page(qtbot, page, tmp_path):
    page.drop_file(str(SAMPLE_ELF))
    assert page.elf_path() == str(SAMPLE_ELF)
    page.drop_file(str(SAMPLE_SVD))
    assert page.current_part() == "peripherals"
    qtbot.waitUntil(lambda: page.svd is not None, timeout=15000)
    page.drop_file(str(saved(tmp_path)))
    assert page.current_part() == "fault"
    analysed(qtbot, page)
    mime = QMimeData()
    for path, accepted in (
        (tmp_path / "app.hex", False),
        (SAMPLE_SVD, True),
        (tmp_path / "a.snapshot.json", True),
    ):
        mime.setUrls([QUrl.fromLocalFile(str(path))])
        enter = QDragEnterEvent(
            QPoint(10, 10),
            Qt.DropAction.CopyAction,
            mime,
            Qt.MouseButton.LeftButton,
            Qt.KeyboardModifier.NoModifier,
        )
        page.dragEnterEvent(enter)
        assert enter.isAccepted() is accepted, path  # Firmware goes on to the window.


# --- peripherals --------------------------------------------------------------------------------------------


def test_the_sample_svd_lists_and_decodes_registers(qtbot, page):
    page.show_part("peripherals")
    assert not page.read_button.isHidden() and page.snapshot_button.isHidden() and page.open_button.isHidden()
    assert page.state_title.text() == "没有 SVD" and "选择 SVD 文件" in page.register_empty.text()
    with_svd(qtbot, page)
    assert page.visible_peripherals() == ["FICR", "TIMER0", "TIMER1", "UART0", "PWM0"]
    assert page.peripheral() == "FICR" and page.state_title.text() == page.svd.name
    assert (
        "5 个外设" in page.state_detail.text() and page.svd_combo.currentText() == "sample-device.svd（文件）"
    )
    page.peripheral_search.setText("timer")
    assert page.visible_peripherals() == ["TIMER0", "TIMER1"]
    page.peripheral_search.setText("fifo")  # Descriptions count too.
    assert page.visible_peripherals() == ["UART0"]
    page.peripheral_search.clear()
    with_svd(qtbot, page, "TIMER1")
    detail = page.peripheral_detail.text()
    assert "基址 0x40011000" in detail and "派生自 TIMER0" in detail and "13 个寄存器" in detail
    rows = registers(page)
    assert list(rows)[:3] == ["TASKS_START", "EVENTS_COMPARE[0]", "EVENTS_COMPARE[1]"]
    assert rows["TASKS_START"].text(VALUE) == "只写" and rows["TASKS_START"].text(ACCESS) == "只写"
    assert rows["STATUS"].text(RESET) == "0x0000" and rows["PRESCALER"].text(RESET) == "0x00000004"
    assert rows["BITMODE"].child(0).text(REGISTER) == "BITMODE [1:0]"
    assert rows["BITMODE"].child(0).text(RESET) == "0 · 16Bit"
    params = page.read_params()
    assert len(params) == 12 and {"address": 0x40011000, "width": 32} not in params
    assert {"address": 0x40011400, "width": 16} in params
    assert "1 个只写寄存器不读取" in page.register_note.text()
    page.show_values(EXAMPLE["read_mmio"]["result"])
    rows = registers(page)
    status = rows["STATUS"]
    assert status.text(VALUE) == "0x0301" and status.font(VALUE).bold()  # Not the reset value.
    assert [status.child(i).text(VALUE) for i in range(status.childCount())] == ["1", "3"]
    assert rows["BITMODE"].child(0).text(VALUE) == "3 · 32Bit"
    assert rows["MODE"].text(VALUE) == "0x00000000" and not rows["MODE"].font(VALUE).bold()
    assert rows["MODE"].child(0).text(VALUE) == "0 · Timer"
    assert rows["EVENTS_COMPARE[0]"].text(VALUE) == "0x00000001" and rows["CC[0]"].text(VALUE) == "—"
    assert "读取于" in page.register_note.text()
    page.fields_button.click()
    assert status.isExpanded()
    with_svd(qtbot, page, "FICR")
    part = registers(page)["PART"]
    assert part.text(VALUE) == "0x00054B15" and part.child(0).text(VALUE) == "0x54B15 · N54L15"
    with_svd(qtbot, page, "PWM0")
    assert list(registers(page)) == [
        "SEQ[0].PTR",
        "SEQ[0].CNT",
        "SEQ[1].PTR",
        "SEQ[1].CNT",
    ]  # Cluster arrays.


def test_a_failed_register_shows_why(qtbot, page):
    with_svd(qtbot, page, "TIMER0")
    page.show_values(
        {"values": [{"address": 0x40010540, "width": 32, "error": "bus_fault", "message": "总线错误"}]}
    )
    cc = registers(page)["CC[0]"]
    assert cc.text(VALUE) == "总线错误" and cc.toolTip(VALUE) == "总线错误"
    page.show_values(
        {"values": [{"address": 0x40010540, "width": 32, "error": "secure", "message": "无权限"}]}
    )
    assert cc.text(VALUE) == "无安全权限"


def test_registers_with_a_read_side_effect_wait_for_confirmation(qtbot, page, monkeypatch):
    page.set_actions(snapshot=True, read=True)
    page.show_part("peripherals")
    with_svd(qtbot, page, "UART0")
    rows = registers(page)
    rxdata = rows["RXDATA"]
    assert rxdata.text(VALUE) == "未读（有副作用）" and "clear" in rxdata.toolTip(VALUE)
    assert {"address": RXDATA, "width": 8} not in page.read_params() and len(page.read_params()) == 3
    assert "1 个寄存器有读取副作用" in page.register_note.text()
    requests = []
    page.read_requested.connect(requests.append)
    asked = []
    monkeypatch.setattr(page, "confirm_side_effect", lambda register: asked.append(register["path"]) or False)
    page.registers.itemDoubleClicked.emit(rxdata, VALUE)
    assert asked == ["UART0.RXDATA"] and requests == []
    monkeypatch.setattr(page, "confirm_side_effect", lambda register: True)
    page.registers.itemDoubleClicked.emit(rxdata, VALUE)
    assert requests == [[{"address": RXDATA, "width": 8}]]
    page.show_values({"values": [{"address": RXDATA, "width": 8, "value": 0x41}]})
    assert rxdata.text(VALUE) == "0x41"
    page.read_button.click()
    assert requests[-1] == page.read_params()
    # A register without a side effect is read at once.
    errors = page._register_at(rows["ERRORSRC"])
    assert page.read_register(errors) and requests[-1] == [{"address": 0x40020480, "width": 32}]


def test_nothing_readable_is_said(qtbot, page):
    with pytest.raises(ToolError, match="请先加载 SVD"):
        page.read_params()


@pytest.mark.skipif(builtin_zip() is None, reason="pyOCD's svd_data.zip is not installed")
def test_the_targets_own_svd_loads_when_connected(qtbot, page):
    page.show_part("peripherals")
    page.set_device({"svd": {"source": "pyocd", "name": "nrf54l15.svd"}})
    qtbot.waitUntil(lambda: page.svd is not None and page._expanded is not None, timeout=30000)
    assert len(page._peripherals) == 183 and page.svd_combo.currentText() == "nrf54l15.svd（目标自带）"
    assert page.peripheral() == "GLOBAL_FICR_NS"
    assert "SVD 未标注读取副作用" in page.register_note.text()
    page.peripheral_search.setText("uarte20")
    assert page.visible_peripherals() == ["GLOBAL_UARTE20_NS", "GLOBAL_UARTE20_S"]
    page.set_device({})  # Disconnected: the SVD stays.
    assert page.svd is not None
    with_svd_file = {"source": "file", "path": str(SAMPLE_SVD)}
    page.load_svd(with_svd_file)
    qtbot.waitUntil(lambda: page.svd is not None and page._expanded is not None, timeout=15000)
    combo = page.svd_combo
    assert [combo.itemText(i) for i in range(combo.count())] == [
        "nrf54l15.svd（目标自带）",
        "sample-device.svd（文件）",
    ]
    assert combo.currentIndex() == 1 and page.config_data()["svd"] == with_svd_file
    page.set_device({"svd": {"source": "pyocd", "name": "nrf54l15.svd"}})  # A chosen file is kept.
    assert page.config_data()["svd"] == with_svd_file


def test_without_the_capabilities_files_still_open(qtbot, page, tmp_path):
    page.set_actions(snapshot=True, read=True)
    assert page.snapshot_button.isEnabled() and page.empty_snapshot.isEnabled()
    page.set_supported(False, False)
    assert not page.snapshot_button.isEnabled() and not page.empty_snapshot.isEnabled()
    assert "不支持" in page.empty_text.text() and "不支持" in page.snapshot_button.toolTip()
    page.open_snapshot(str(saved(tmp_path)))
    analysed(qtbot, page)
    with_svd(qtbot, page, "TIMER1")
    assert not page.read_button.isEnabled() and "不支持" in page.read_button.toolTip()
    assert not page.read_register(page._register_at(registers(page)["STATUS"]))
    page.set_supported(True, True)
    assert page.read_button.isEnabled() and page.snapshot_button.isEnabled()


def test_the_view_is_kept(qtbot, page, snapshot_dir, tmp_path):
    page.show_part("peripherals")
    page.basis_button.setChecked(True)
    page.set_snapshot_dir(str(tmp_path / "mine"))
    with_svd(qtbot, page, "UART0")
    data = page.view_data()
    assert data == {
        "part": "peripherals",
        "panel": True,
        "basis": True,
        "snapshot_dir": str(tmp_path / "mine"),
        "peripheral": "UART0",
    }
    other = DiagnosticsPage()
    qtbot.addWidget(other)
    other.apply_view(data)  # Before the SVD, as when the window starts.
    other.apply_config({"svd": {"source": "file", "path": str(SAMPLE_SVD)}})
    qtbot.waitUntil(lambda: other.peripheral() == "UART0" and other._expanded is not None, timeout=15000)
    assert other.view_data() == data
    other.apply_view({"part": "nothing", "panel": "no", "snapshot_dir": 3})
    assert other.view_data() == data
    other.set_snapshot_dir(str(snapshot_dir))
    assert other.view_data()["snapshot_dir"] == ""  # The default follows the tool.
    other.wait(5000)


# --- in the main window, with the demo worker -------------------------------------------------------------


def idle(window) -> bool:
    return window.client.ready and not window.client.busy and window._flow is None


@pytest.fixture
def window(qtbot, qapp, tmp_path):
    QStandardPaths.setTestModeEnabled(True)
    qapp.setStyle("Fusion")
    widget = MainWindow(demo=True, demo_scenario="fault", settings_path=str(tmp_path / "settings.local.json"))
    widget.show()
    qtbot.addWidget(widget)
    qtbot.waitUntil(lambda: idle(widget) and widget.connection.probe_count() == 2, timeout=15000)
    yield widget
    qtbot.waitUntil(lambda: not widget.client.busy and widget._flow is None, timeout=10000)
    widget.close()


def log(window) -> str:
    return window.console.toPlainText()


def snapshot_taken(qtbot, window) -> dict:
    page = window.diagnostics
    assert page.snapshot_button.isEnabled()
    page.snapshot_button.click()
    qtbot.waitUntil(lambda: idle(window) and page.report is not None, timeout=15000)
    return page.snapshot


def test_the_diagnostics_page_is_the_ninth_entry(window):
    assert PAGES[-1] == "diagnostics" and NAVIGATION[-1] == ("诊断", "pulse")
    assert window.pages.widget(DIAGNOSTICS) is window.diagnostics
    shortcut = next(item for item in window.findChildren(QShortcut) if item.key().toString() == "Ctrl+9")
    shortcut.activated.emit()
    assert window._current_page() == "diagnostics" and window.nav.button(DIAGNOSTICS).isChecked()
    rail = window.nav.button(0).parentWidget()
    assert rail.minimumSizeHint().height() <= window.minimumHeight()  # Nine entries fit.


def test_a_snapshot_of_the_faulted_target(qtbot, window):
    connection = window.connection
    connection.mode.setCurrentIndex(connection.mode.findData("halt"))
    window._navigate(DIAGNOSTICS)
    page = window.diagnostics
    with_elf(qtbot, page)
    assert not window.connected
    snapshot = snapshot_taken(qtbot, window)
    assert page.report["title"] == "UsageFault：整数除以零" and page.report["location"]["function"] == "scale"
    assert (
        snapshot["state_before"] == "RUNNING" and snapshot["halted"] and snapshot["state_after"] == "RUNNING"
    )
    assert snapshot["request"] == page.snapshot_params()
    assert window._device["state"] == "RUNNING"  # Only the snapshot paused it, and it resumed.
    text = log(window)
    assert "读取快照以附加方式连接：不复位、不暂停目标" in text
    assert "已读取快照：Cortex-M33，读取前运行中，暂停后读取，读取后运行中" in text
    assert "故障分析：UsageFault：整数除以零" in text
    assert page.save_button.isEnabled() and page.banner.isHidden()


def test_keeping_the_target_halted(qtbot, window):
    window._navigate(DIAGNOSTICS)
    page = window.diagnostics
    page.keep_halted.setChecked(True)
    page.stack_combo.setCurrentIndex(page.stack_combo.findData(4096))
    snapshot = snapshot_taken(qtbot, window)
    assert snapshot["request"]["keep_halted"] is True and snapshot["request"]["stack_bytes"] == 4096
    assert snapshot["state_after"] == "HALTED" and window._device["state"] == "HALTED"
    assert "读取后已暂停" in log(window)


def test_reading_peripheral_registers(qtbot, window, monkeypatch):
    window._navigate(DIAGNOSTICS)
    page = window.diagnostics
    page.show_part("peripherals")
    with_svd(qtbot, page, "TIMER1")
    monkeypatch.setattr(window_module, "MAX_MMIO", 5)  # Twelve registers in three commands.
    page.read_button.click()
    qtbot.waitUntil(lambda: idle(window) and "TIMER1" in page._read_at, timeout=15000)
    rows = registers(page)
    assert rows["STATUS"].text(VALUE) == "0x0301" and rows["BITMODE"].child(0).text(VALUE) == "3 · 32Bit"
    assert all(rows[name].text(VALUE).startswith("0x") for name in rows if name != "TASKS_START")
    text = log(window)
    assert text.count("→ read_mmio") == 3 and "已读取 TIMER1：12 个寄存器" in text
    assert "读取外设以附加方式连接" not in text  # The connection bar already attaches.
    assert window._device["state"] == "RUNNING"  # Reading does not halt.


def test_the_connected_backend_decides_what_can_be_read(qtbot, window):
    window._navigate(DIAGNOSTICS)
    page = window.diagnostics
    snapshot_taken(qtbot, window)
    assert window.connected
    window._device["capabilities"] = [
        item for item in window._device["capabilities"] if item not in {"core_snapshot", "read_mmio"}
    ]
    window._update_enabled()
    assert not page.snapshot_button.isEnabled() and "不支持" in page.snapshot_button.toolTip()
    window._connection_changed(False)  # Before connecting again, the capabilities are not known.
    assert page.snapshot_button.isEnabled()


def test_the_elf_of_the_variable_page_is_offered(qtbot, window):
    window.variables.set_elf(str(SAMPLE_ELF))
    page = window.diagnostics
    assert page._shared["watch"] == str(SAMPLE_ELF) and page.use_watch.isVisibleTo(page)


def test_the_diagnostics_settings_are_kept(qtbot, qapp, tmp_path):
    QStandardPaths.setTestModeEnabled(True)
    settings = tmp_path / "settings.local.json"
    first = MainWindow(demo=True, demo_scenario="fault", settings_path=str(settings))
    qtbot.addWidget(first)
    first.show()
    qtbot.waitUntil(lambda: idle(first), timeout=15000)
    page = first.diagnostics
    with_elf(qtbot, page)
    page.keep_halted.setChecked(True)
    page.stack_combo.setCurrentIndex(page.stack_combo.findData(256))
    page.show_part("peripherals")
    with_svd(qtbot, page, "UART0")
    first._navigate(DIAGNOSTICS)
    first.close()
    saved_settings = json.loads(settings.read_text(encoding="utf-8"))
    assert saved_settings["diagnostics"]["stack_bytes"] == 256
    assert saved_settings["ui"]["diagnostics"]["peripheral"] == "UART0"
    second = MainWindow(demo=True, demo_scenario="fault", settings_path=str(settings))
    qtbot.addWidget(second)
    second.show()
    page = second.diagnostics
    qtbot.waitUntil(
        lambda: (
            idle(second)
            and page.elf is not None
            and page.peripheral() == "UART0"
            and page._expanded is not None
        ),
        timeout=15000,
    )
    assert second._current_page() == "diagnostics" and page.current_part() == "peripherals"
    assert page.snapshot_params() == {"halt": True, "keep_halted": True, "stack_bytes": 256, "code_bytes": 32}
    assert page.elf_path() == str(SAMPLE_ELF)
    second.close()
