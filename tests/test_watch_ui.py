"""Variable page on its own, and wired into the main window with the demo worker (docs/watch-api.md)."""

import base64
import csv
import json
import shutil
import struct
from pathlib import Path

import pytest
from PySide6.QtCore import QMimeData, QPointF, QStandardPaths, Qt, QUrl
from PySide6.QtGui import QDragEnterEvent, QDropEvent

from daplink_tools.core.models import ToolError
from daplink_tools.settings import save_profile
from daplink_tools.ui import theme
from daplink_tools.ui.main_window import NAVIGATION, PAGES, MainWindow
from daplink_tools.ui.watch_chart import MAX_SERIES, MIN_HISTORY, SERIES_COLORS
from daplink_tools.ui.watch_page import PLOT, VALUE, WatchPage

ROOT = Path(__file__).resolve().parents[1]
SAMPLE_ELF = ROOT / "examples" / "sample-firmware" / "sample.elf"
WATCH = PAGES.index("watch")
RAM = {"name": "RAM", "start": 0x20000000, "length": 0x40000, "kind": "ram"}
FLASH = {"name": "RRAM", "start": 0, "length": 0x17D000, "kind": "flash"}
STARTED = "2026-12-21T10:00:00.000+08:00"


def click(qtbot, widget):
    qtbot.mouseClick(widget, Qt.MouseButton.LeftButton)


@pytest.fixture
def page(qtbot, qapp):
    QStandardPaths.setTestModeEnabled(True)
    qapp.setStyle("Fusion")
    theme.apply(qapp, theme.LIGHT)
    widget = WatchPage()
    widget.resize(1400, 900)
    widget.show()
    qtbot.addWidget(widget)
    yield widget
    widget.wait(5000)


def loaded(qtbot, page, path=SAMPLE_ELF) -> None:
    page.set_elf(str(path))
    qtbot.waitUntil(lambda: page.elf is not None and page._elf_note == "", timeout=15000)


def add_manual(page, address: int, kind: str = "u32", count: int = 1, endian: str = "little") -> int:
    """Through the form, as by hand; returns the new row's uid."""
    form = page.form
    form.open_new(page.manual_button)
    form.address.setText(hex(address))
    form.kind.setCurrentIndex(form.kind.findData(kind))
    form.count.setValue(count)
    form.endian.setCurrentIndex(1 if endian == "big" else 0)
    form.ok.click()
    assert form.isHidden(), form.error.text()
    return page.model.rows[-1].uid


def uid_of(page, name: str) -> int:
    return next(row.uid for row in page.model.rows if row.name == name)


def plot(page, uid: int, on: bool = True) -> None:
    model = page.model
    state = Qt.CheckState.Checked if on else Qt.CheckState.Unchecked
    assert model.setData(model.index(model.position(uid), PLOT), state, Qt.ItemDataRole.CheckStateRole)


def shown(page, uid: int, column: int = VALUE) -> str:
    model = page.model
    return model.data(model.index(model.position(uid), column))


def watch_state(stream: str, state: str, reason: str, **extra) -> dict:
    return {
        "event": "watch_state",
        "stream_id": stream,
        "state": state,
        "reason": reason,
        "interval_ms": 100,
        "ranges": 0,
        "bytes": 0,
        "samples": 0,
        "missed": 0,
        "started": STARTED,
        "connected": True,
        **extra,
    }


def begin(page, stream: str = "watch-1") -> dict:
    """What the window does: take the parameters; the worker then reports the watch started."""
    params = page.start_params()
    ranges = params["ranges"]
    page.handle_event(
        watch_state(
            stream,
            "running",
            "started",
            interval_ms=params["interval_ms"],
            ranges=len(ranges),
            bytes=sum(entry["length"] for entry in ranges),
        )
    )
    return params


def watch_data(stream: str, rows: list[bytes], first: int = 0, cpu: str = "RUNNING", missed: int = 0) -> dict:
    return {
        "event": "watch_data",
        "stream_id": stream,
        "missed": missed,
        "samples": [
            {
                "seq": first + index,
                "t": (first + index) * 0.1,
                "span_ms": 1.0,
                "cpu": cpu,
                "data": base64.b64encode(raw).decode("ascii"),
            }
            for index, raw in enumerate(rows)
        ],
    }


def drawn(qtbot, page) -> None:
    qtbot.waitUntil(lambda: page._drawn and not page._refresh_timer.isActive(), timeout=3000)


# --- page on its own: ELF and adding -------------------------------------------------------------


def test_the_elf_names_the_variables_and_search_offers_them(qtbot, page):
    assert not page.search.isEnabled() and "先在右侧加载固件的 ELF" in page.empty_items.text()
    assert page.manual_button.isEnabled()  # Addresses need no ELF.
    loaded(qtbot, page)
    assert page.elf_status.text().startswith("sample.elf · 12 个变量 · DWARF ")
    assert page.search.isEnabled() and "搜索变量" in page.empty_items.text()
    page.search.setText("g_te")
    page._search()
    names = [
        page.search_model.item(row).data(Qt.ItemDataRole.UserRole)
        for row in range(page.search_model.rowCount())
    ]
    assert "g_temperature" in names and "main" not in names  # Functions are not variables.


def test_a_file_that_is_not_an_elf_is_explained(qtbot, page, tmp_path):
    bad = tmp_path / "app.elf"
    bad.write_bytes(b"not an elf")
    page.set_elf(str(bad))
    qtbot.waitUntil(lambda: page._elf_note == "failed", timeout=5000)
    assert page.elf_status.text().startswith("无法使用这个 ELF：")
    assert page.elf_status.property("role") == "danger" and not page.search.isEnabled()
    loaded(qtbot, page)  # Choosing a good one again recovers.
    assert page.elf_status.property("role") == "muted"


@pytest.mark.parametrize("keyboard", [True, False], ids=["return", "click"])
def test_choosing_a_search_result_adds_it_once_and_clears_the_box(qtbot, page, keyboard):
    loaded(qtbot, page)
    page.activateWindow()
    page.search.setFocus()
    qtbot.waitUntil(page.search.hasFocus)
    qtbot.keyClicks(page.search, "g_t")
    popup = page.completer.popup()
    qtbot.waitUntil(popup.isVisible, timeout=3000)
    names = [
        page.completer.completionModel().index(row, 0).data(Qt.ItemDataRole.UserRole) for row in range(2)
    ]
    target = names[1]
    if keyboard:  # Down twice highlights the second result and puts it into the box; Return adds it.
        qtbot.keyClick(popup, Qt.Key.Key_Down)
        qtbot.keyClick(popup, Qt.Key.Key_Down)
        assert page.search.text() == target
        qtbot.keyClick(popup, Qt.Key.Key_Return)
    else:
        index = page.completer.completionModel().index(1, 0)
        qtbot.mouseClick(popup.viewport(), Qt.MouseButton.LeftButton, pos=popup.visualRect(index).center())
    qtbot.waitUntil(lambda: bool(page.model.rows), timeout=2000)
    qtbot.wait(50)
    assert [row.name for row in page.model.rows] == [target]
    assert page.add_note.text() == f"已添加 {target}。"  # Not "already in the list": added once.
    assert page.search.text() == "" and not popup.isVisible()


def test_a_struct_gives_its_members_and_repeats_are_skipped(qtbot, page):
    loaded(qtbot, page)
    assert page.add_expression("g_tick") == 1
    assert page.add_note.text() == "已添加 g_tick。"
    assert page.add_expression("g_state") == 21
    assert page.add_note.text() == "g_state 展开为 21 项，添加了 21 项。"
    assert page.add_expression("g_state.mode") == 0
    assert page.add_note.text() == "1 项已在列表中。"
    assert page.count_label.text().startswith("22 / 64 项 · ")
    assert page.add_expression("no_such_variable") == 0
    assert page.add_note.property("role") == "danger"
    assert shown(page, uid_of(page, "g_state.mode")) == "—"  # Nothing read yet.


def test_adding_by_address_stays_in_ram_and_flash(qtbot, page):
    page.set_regions([FLASH, RAM, {"name": "UICR", "start": 0x00FFD000, "length": 0x1000, "kind": "flash"}])
    click(qtbot, page.manual_button)
    form = page.form
    assert form.isVisible() and form.heading.text() == "按地址添加"
    form.address.setText("0x40000000")  # A peripheral: reading it can have side effects.
    click(qtbot, form.ok)
    assert form.isVisible() and "不在内存图的 RAM 或 Flash 内" in form.error.text()
    form.address.setText("0x2003FFFE")  # Runs past the end of RAM.
    click(qtbot, form.ok)
    assert form.isVisible()
    uid = add_manual(page, 0x20000080, "i16", count=2, endian="big")
    row = page.model.row(uid)
    assert row.spec == {"address": "0x20000080", "kind": "i16", "count": 2, "endian": "big"}
    assert row.item["size"] == 4 and shown(page, uid, 3) == "i16[2] · 大端"
    page.set_regions([])  # Not connected: the memory map is unknown and the address is taken.
    add_manual(page, 0x40000000)


def test_reading_a_row_as_another_type(qtbot, page):
    uid = add_manual(page, 0x20000078)
    plot(page, uid)
    assert page.model.row(uid).plot
    page._retype(uid)
    form = page.form
    assert form.heading.text() == "按类型读取 0x20000078" and form.address.isReadOnly()
    assert form.kind.currentData() == "u32" and form.count.value() == 1
    form.kind.setCurrentIndex(form.kind.findData("u16"))
    form.count.setValue(2)
    form.ok.click()
    row = page.model.row(uid)
    assert row.spec == {"address": "0x20000078", "kind": "u16", "count": 2, "endian": "little"}
    assert not row.plot and row.slot is None  # An array is not one line over time.
    assert page.chart._entries == []


def test_line_colours_follow_the_rows_and_stop_at_eight(qtbot, page):
    loaded(qtbot, page)
    page.add_expression("g_state")
    model = page.model
    lines = [
        row.uid
        for row in model.rows
        if model.flags(model.index(model.position(row.uid), PLOT)) & Qt.ItemFlag.ItemIsUserCheckable
    ]
    assert len(lines) > MAX_SERIES
    assert not model.flags(model.index(model.position(uid_of(page, "g_state.sensors[0].history")), PLOT)) & (
        Qt.ItemFlag.ItemIsUserCheckable
    )
    for uid in lines[:3]:
        plot(page, uid)
    assert [model.row(uid).slot for uid in lines[:3]] == [0, 1, 2]
    plot(page, lines[0], False)
    assert model.row(lines[0]).slot is None
    assert [model.row(uid).slot for uid in lines[1:3]] == [1, 2]  # The others keep their colours.
    plot(page, lines[3])
    assert model.row(lines[3]).slot == 0  # The colour set free.
    for uid in lines[4 : MAX_SERIES + 1]:
        plot(page, uid)
    assert sum(row.plot for row in model.rows) == MAX_SERIES
    plot(page, lines[MAX_SERIES + 1])
    assert not model.row(lines[MAX_SERIES + 1]).plot
    assert page.add_note.text() == f"最多同时画 {MAX_SERIES} 条曲线；先取消勾选一条。"
    assert sorted(entry[2] for entry in page.chart._entries) == list(range(MAX_SERIES))
    decoration = model.data(model.index(model.position(lines[3]), PLOT), Qt.ItemDataRole.DecorationRole)
    assert decoration is not None and not decoration.isNull()


def test_a_note_about_what_was_added_goes_while_errors_stay(qtbot, page):
    page._note_timer.setInterval(50)
    add_manual(page, 0x20000078)
    assert page.add_note.isVisible()
    qtbot.waitUntil(page.add_note.isHidden, timeout=2000)  # The table gets its row back.
    page.add_expression("g_tick")  # No ELF loaded.
    assert page.add_note.isVisible() and page.add_note.property("role") == "danger"
    qtbot.wait(200)
    assert page.add_note.isVisible()


def test_a_narrow_page_hides_the_panel_without_forgetting_it(qtbot, page):
    page.resize(900, 700)
    qtbot.waitUntil(page.panel.isHidden)
    assert not page.panel_button.isChecked() and page.view_data()["panel"]
    click(qtbot, page.panel_button)  # Still opens it on request.
    assert page.panel.isVisible()
    click(qtbot, page.panel_button)
    page.resize(1400, 900)
    qtbot.wait(50)
    assert page.panel.isHidden() and not page.view_data()["panel"]  # Closed by hand: stays closed.
    page.apply_view({"panel": True})
    assert page.panel.isVisible() and page.panel_button.isChecked()


def test_a_banner_does_not_make_the_page_scroll(qtbot, page):
    page.resize(1100, 690)
    for address in (0x20000078, 0x2000006C, 0x20000004):
        add_manual(page, address)
    body = "sample.elf 没有变化，变量地址不变，可以直接继续。" * 3  # Wraps.
    page.show_banner("warning", "固件已写入，采样已暂停", body, ("继续采样", lambda: None))
    qtbot.wait(100)
    assert not page.scroll.verticalScrollBar().isVisible()
    assert page.split.height() > page.split.minimumSizeHint().height()  # It still fills the page.


# --- page on its own: sampling -------------------------------------------------------------------


def test_starting_needs_rows_that_resolve_and_a_valid_period(qtbot, page):
    with pytest.raises(ToolError, match="请先添加要观察的变量"):
        page.start_params()
    page.apply_config({"items": [{"expression": "g_tick"}]})  # No ELF to resolve it in.
    assert page.model.rows[0].error and not page.start_button.isEnabled()
    with pytest.raises(ToolError, match="标红的行解析失败"):
        page.start_params()
    add_manual(page, 0x20000078)
    page.interval.setText("5")
    assert page.interval.property("invalid")
    with pytest.raises(ToolError, match="采样周期须在 10–60000 ms 之间"):
        page.start_params()
    page.interval.setText("20")
    params = page.start_params()
    assert params == {"interval_ms": 20, "ranges": [{"address": "0x20000078", "length": 4}]}


def test_start_follows_the_window_and_the_backend(page):
    add_manual(page, 0x20000078)
    assert not page.start_button.isEnabled()  # The window has not allowed it yet.
    page.set_actions(start=True, control=True)
    assert page.start_button.isEnabled()
    page.set_supported(False)
    assert not page.start_button.isEnabled() and page.start_button.toolTip() == "当前后端不支持变量采样"
    assert page.state_detail.text() == "当前后端不支持变量采样"
    page.set_supported(True)
    assert page.start_button.isEnabled()


def test_samples_fill_the_table_and_the_curves(qtbot, page):
    page.set_actions(start=True, control=True)
    tick = add_manual(page, 0x20000078)
    temperature = add_manual(page, 0x2000006C, "f32")
    wave = add_manual(page, 0x2000007C, "i16", count=16)
    plot(page, tick)
    plot(page, temperature)
    begin(page)
    assert page.active and page.start_button.isHidden() and page.stop_button.isVisible()
    assert page.state_title.text() == "采样中" and page.pause_button.text() == "暂停"
    rows = [struct.pack("<If16h", 100 * i, 21.5 + i / 100, *[i + k for k in range(16)]) for i in range(50)]
    page.handle_event(watch_data("watch-1", rows))
    page.handle_event(watch_data("watch-0", rows))  # Another watch's late data is ignored.
    drawn(qtbot, page)
    assert shown(page, tick) == "4900" and shown(page, temperature) == "21.99"
    assert shown(page, wave).startswith("[49, 50, 51")
    assert len(page.history) == 50 and not page.chart.is_empty
    assert page.chart_note.text() == "运行中采样，各项不是同一时刻读取（本次 1.0 ms）"
    assert page.stats.text().startswith("采样 50 · 跳过 0 · 读取 1.0 ms · CPU 运行中")
    assert page.state_detail.text() == "100 ms · 50 个采样"
    page.hex_button.setChecked(True)
    assert shown(page, tick) == "0x00001324"
    page.handle_event(watch_data("watch-1", rows[:1], first=50, cpu="HALTED"))
    drawn(qtbot, page)
    assert page.chart_note.text() == "CPU 暂停时采样：各项是同一时刻的值"
    page.show_wave(wave)
    drawn(qtbot, page)
    assert page.mode.currentIndex() == 1 and not page.chart.is_empty
    assert page.wave_combo.currentData() == wave and page.wave_combo.isVisible()
    assert page.chart._wave.count() == 16


def test_end_labels_show_only_while_they_stay_apart(qtbot, page):
    tick = add_manual(page, 0x20000078)
    level = add_manual(page, 0x2000006C, "f32")
    plot(page, level)
    begin(page)
    page.handle_event(watch_data("watch-1", [struct.pack("<If", 50 * i, 50 * i + 0.5) for i in range(20)]))
    drawn(qtbot, page)
    assert page.chart.labels_shown() == ["950.5"]
    plot(page, tick)  # 950 and 950.5: the two ends meet, so neither value is written there.
    drawn(qtbot, page)
    assert page.chart.labels_shown() == []
    assert len(page.chart._chart.legend().markers()) >= 2  # The legend names them instead.
    plot(page, tick, False)
    drawn(qtbot, page)
    assert page.chart.labels_shown() == ["950.5"]
    plot(page, tick)
    drawn(qtbot, page)
    html, _x = page.chart.readout(page.chart._chart.plotArea().center())
    assert "0x20000078" in html and "0x2000006C" in html and "<b>" in html


def test_rescaling_never_lays_out_thousands_of_ticks(qtbot, page):
    tick = add_manual(page, 0x20000078)
    level = add_manual(page, 0x2000006C, "f32")
    wave = add_manual(page, 0x2000007C, "i16", count=16)
    plot(page, level)
    begin(page)
    shape = [1000, -1000] * 8
    rows = [struct.pack("<If16h", 30000 + i, 21.5 + i / 100, *shape) for i in range(20)]
    page.handle_event(watch_data("watch-1", rows))
    drawn(qtbot, page)
    counts = []
    for axis in (page.chart.x_axis, page.chart.y_axis):

        def count(*_, axis=axis):
            counts.append((axis.max() - axis.min()) / axis.tickInterval())

        axis.rangeChanged.connect(count)
        axis.tickIntervalChanged.connect(count)
    plot(page, tick)  # 30000 joins 21.5 on the scale whose ticks were 0.05 apart.
    drawn(qtbot, page)
    page.show_wave(wave)  # And ±1000 by index.
    drawn(qtbot, page)
    page.mode.setCurrentIndex(0)
    drawn(qtbot, page)
    assert counts and max(counts) <= 100


def test_waiting_and_failing_watches_say_what_to_do(qtbot, page):
    add_manual(page, 0x20000078)
    page.set_actions(start=True, control=True)
    begin(page)
    resumed = []
    page.resume_requested.connect(lambda: resumed.append(True))
    page.handle_event(watch_state("watch-1", "waiting", "transport_lost", error="USB 断开", connected=False))
    assert page.state_title.text() == "连接中断，等待恢复" and "USB 断开" in page.state_detail.text()
    page.handle_event(watch_state("watch-1", "error", "read_failed", error="读取 0x20000078（4 字节）失败"))
    assert page.banner.title.text() == "读取失败，采样已停下" and page.pause_button.text() == "继续"
    assert page.banner.action_button.text() == "重试"
    click(qtbot, page.banner.action_button)
    assert resumed == [True]
    page.handle_event(watch_state("watch-1", "running", "user"))
    assert page.banner.isHidden() and page.pause_button.text() == "暂停"
    page.handle_event(watch_state("watch-1", "paused", "operation"))
    assert page.state_title.text() == "前台任务进行中，采样暂停" and not page.pause_button.isEnabled()
    page.handle_event(watch_state("watch-1", "paused", "operation_failed"))
    assert page.banner.title.text() == "采样保持暂停" and page.pause_button.isEnabled()
    page.handle_event(watch_state("watch-1", "stopped", "user"))
    assert page.banner.isHidden() and not page.active and page.state_title.text() == "已停止"
    assert page.start_button.isVisible() and page.stop_button.isHidden()


def test_rows_changed_while_sampling_offer_a_restart(qtbot, page):
    page.set_actions(start=True, control=True)
    add_manual(page, 0x20000078)
    begin(page)
    assert page.start_button.isHidden()
    add_manual(page, 0x2000006C, "f32")
    assert page.start_button.isVisible() and page.start_button.text() == "按新列表重新开始"
    assert "观察项有变化，重新开始后生效" in page.state_detail.text()
    page.handle_event(watch_data("watch-1", [struct.pack("<I", 7)]))
    drawn(qtbot, page)
    assert shown(page, page.model.rows[0].uid) == "7" and shown(page, page.model.rows[1].uid) == "—"
    begin(page, "watch-2")  # The worker stops the old watch (replaced) and starts the new one.
    page.handle_event(watch_state("watch-1", "stopped", "replaced"))  # Late: the old one is gone.
    assert page.stream.id == "watch-2" and page.active and page.start_button.isHidden()
    assert shown(page, page.model.rows[0].uid) == "—"  # A new watch starts with nothing read.


def test_a_full_display_history_points_to_the_record(qtbot, page):
    plot(page, add_manual(page, 0x20000078))
    page.set_history_size(MIN_HISTORY)
    begin(page)
    count = MIN_HISTORY + 300
    page.handle_event(watch_data("watch-1", [struct.pack("<I", i) for i in range(count)]))
    drawn(qtbot, page)
    assert page.history.dropped > 0 and len(page.history) <= MIN_HISTORY + 256
    assert page.history.t[-1] == pytest.approx((count - 1) * 0.1)  # The newest stay.
    assert page.history_note.text() == (
        f"显示缓存已满，只保留最近 {MIN_HISTORY:,} 个采样；需要完整数据请开启记录"
    )


# --- page on its own: records --------------------------------------------------------------------


def test_a_record_keeps_every_sample(qtbot, page, watch_dir):
    tick = add_manual(page, 0x20000078)
    add_manual(page, 0x2000006C, "f32")
    page.record_button.setChecked(True)
    assert page.record_status.text() == "开始采样后记录到文件。"
    begin(page)
    qtbot.waitUntil(lambda: page.record_path() != "", timeout=5000)
    page.handle_event(watch_data("watch-1", [struct.pack("<If", i, 0.5) for i in range(30)]))
    page.handle_event(watch_data("watch-1", [struct.pack("<If", i, 1.5) for i in range(30, 50)], first=30))
    assert page.record_button.text() == "记录中"
    page.handle_event(watch_state("watch-1", "stopped", "user", samples=50))
    qtbot.waitUntil(lambda: page.record_status.text().startswith("已保存"), timeout=5000)
    path = Path(page.record_path())
    assert path.parent == watch_dir and page.record_status.text() == f"已保存 {path.name} · 50 行"
    with path.open(encoding="utf-8-sig", newline="") as file:
        rows = list(csv.reader(file))
    assert rows[0] == ["seq", "time_s", "wall_time", "cpu", "span_ms", "0x20000078", "0x2000006C"]
    assert len(rows) == 51 and rows[-1][0] == "49" and rows[-1][-1] == "1.5"
    assert rows[1][2] == "2026-12-21T10:00:00.000+08:00"
    meta = json.loads(path.with_name(path.name[: -len(".csv")] + ".watch.json").read_text(encoding="utf-8"))
    assert meta["closed"]["samples"] == 50 and meta["closed"]["reason"] == "user"
    assert meta["interval_ms"] == 100 and meta["elf"] is None
    assert page.record_button.isChecked() and page.record_button.text() == "记录"  # Armed for the next.
    assert shown(page, tick) == "49"


def test_records_can_start_and_stop_while_sampling(qtbot, page, watch_dir):
    add_manual(page, 0x20000078)
    begin(page)
    page.handle_event(watch_data("watch-1", [struct.pack("<I", 1)] * 5))
    page.record_button.setChecked(True)  # From now on.
    qtbot.waitUntil(lambda: page.record_path() != "", timeout=5000)
    page.handle_event(watch_data("watch-1", [struct.pack("<I", 2)] * 3, first=5))
    page.record_button.setChecked(False)
    qtbot.waitUntil(lambda: page.record_status.text().startswith("已保存"), timeout=5000)
    assert page.record_status.text().endswith(" · 3 行")
    assert page.active  # Sampling goes on.
    assert [path.suffix for path in sorted(watch_dir.iterdir())] == [".csv", ".json"]


def test_a_record_that_cannot_be_written_stops_without_stopping_the_watch(qtbot, page, tmp_path):
    blocker = tmp_path / "taken"
    blocker.write_text("a file, not a folder", encoding="utf-8")
    page.set_record_dir(str(blocker))
    add_manual(page, 0x20000078)
    page.record_button.setChecked(True)
    begin(page)
    qtbot.waitUntil(lambda: not page.banner.isHidden(), timeout=5000)
    assert page.banner.title.text() == "记录已停止"
    assert "采样继续进行" in page.banner.body.text()
    assert not page.record_button.isChecked() and page.record_status.text().startswith("记录出错：")
    assert page.active


# --- page on its own: settings -------------------------------------------------------------------


def test_rows_and_view_survive_a_restart(qtbot, qapp, page):
    loaded(qtbot, page)
    page.add_expression("g_tick")
    page.add_expression("g_temperature")
    plot(page, uid_of(page, "g_temperature"))
    add_manual(page, 0x20000080, "u16")
    page.interval.setText("50")
    page.hex_button.setChecked(True)
    page.window_combo.setCurrentIndex(page.window_combo.findData(60.0))
    page.set_history_size(MIN_HISTORY)
    config, view = page.config_data(), page.view_data()
    assert config == {
        "elf": str(SAMPLE_ELF),
        "interval_ms": 50,
        "items": [
            {"expression": "g_tick"},
            {"expression": "g_temperature", "plot": True},
            {"address": "0x20000080", "kind": "u16", "count": 1, "endian": "little"},
        ],
    }
    assert view["record_dir"] == ""  # The default folder follows the tool.
    second = WatchPage()
    qtbot.addWidget(second)
    second.apply_config(json.loads(json.dumps(config)))
    second.apply_view(json.loads(json.dumps(view)))
    try:
        qtbot.waitUntil(lambda: all(row.item is not None for row in second.model.rows), timeout=10000)
        assert [row.name for row in second.model.rows] == ["g_tick", "g_temperature", "0x20000080"]
        assert [row.slot for row in second.model.rows] == [None, 0, None]
        assert second.interval.text() == "50"
        restored = second.view_data()
        assert {key: restored[key] for key in view if key != "split"} == {
            key: view[key] for key in view if key != "split"
        }
        assert second.chart.window == 60.0 and second.model.hex_mode
    finally:
        second.wait(5000)


def test_settings_of_the_wrong_type_are_ignored(page):
    page.apply_config({"interval_ms": True, "elf": 3, "items": [1, {"expression": 5}, {"other": 1}, None]})
    assert page.interval.text() == "100" and page.model.rows == [] and page.elf_path() == ""
    page.apply_config("not a dict")
    page.apply_view({"history": "many", "window": True, "mode": "spiral", "hex": 1, "split": [0, -1]})
    assert page.view_data()["history"] == 100_000 and page.view_data()["mode"] == "time"
    page.apply_view({"record_dir": ""})
    assert page.view_data()["record_dir"] == ""


def test_dark_theme_gives_the_dark_line_colours(qtbot, qapp, page):
    uid = add_manual(page, 0x20000078)
    plot(page, uid)
    assert page.chart._lines[uid].color().name() == SERIES_COLORS["light"][0]
    theme.apply(qapp, theme.DARK)
    try:
        page.refresh_colors()
        assert page.chart._lines[uid].color().name() == SERIES_COLORS["dark"][0]
    finally:
        theme.apply(qapp, theme.LIGHT)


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


def log(window) -> str:
    return window.console.toPlainText()


def sampling(window) -> bool:
    page = window.variables
    return (
        idle(window)
        and page.snapshot.get("state") == "running"
        and page.stream is not None
        and page.stream.last is not None
    )


def start_watch(qtbot, window, *expressions, elf=SAMPLE_ELF):
    window._navigate(WATCH)
    page = window.variables
    loaded(qtbot, page, elf)
    for expression in expressions:
        assert page.add_expression(expression)
    click(qtbot, page.start_button)
    qtbot.waitUntil(lambda: sampling(window), timeout=15000)
    return page


def test_watching_attaches_and_follows_the_running_firmware(qtbot, window):
    assert NAVIGATION[WATCH] == ("变量", "chart")
    connection = window.connection
    connection.mode.setCurrentIndex(connection.mode.findData("halt"))
    window._navigate(WATCH)
    page = window.variables
    assert page.start_button.isHidden() is False and window.watch_pill.isHidden()
    page = start_watch(qtbot, window, "g_tick", "g_temperature", "g_samples")
    assert window.connected and window._device.get("state") == "RUNNING"
    assert "变量采样以附加方式连接：不复位、不暂停目标" in log(window)
    assert connection.raw_config()["connect_mode"] == "halt"  # The saved choice is untouched.
    assert "开始变量采样：3 项，40 字节，周期 100 ms" in log(window)
    first = page.model.rows[0].value
    qtbot.waitUntil(lambda: page.model.rows[0].value > first, timeout=5000)  # g_tick counts milliseconds.
    assert 19.9 < page.model.rows[1].value < 23.1 and len(page.model.rows[2].value) == 16
    assert page.state_title.text() == "采样中" and page.stop_button.isVisible()
    window._navigate(0)
    assert not window.watch_pill.isHidden() and window.watch_pill.text() == "变量采样中"
    click(qtbot, window.watch_pill)  # The status bar leads back to the variables.
    assert window._current_page() == "watch"


def test_pause_resume_and_stop(qtbot, window):
    page = start_watch(qtbot, window, "g_tick")
    click(qtbot, page.pause_button)
    qtbot.waitUntil(lambda: idle(window) and page.snapshot.get("state") == "paused", timeout=5000)
    assert page.pause_button.text() == "继续" and page.state_title.text() == "已暂停"
    assert window.watch_pill.text() == "变量采样暂停"
    count = page.snapshot["samples"]
    qtbot.wait(400)
    assert page.snapshot["samples"] == count  # Nothing is read while paused.
    click(qtbot, page.pause_button)
    qtbot.waitUntil(lambda: idle(window) and page.snapshot.get("state") == "running", timeout=5000)
    qtbot.waitUntil(lambda: page.snapshot["samples"] > count, timeout=5000)
    click(qtbot, page.stop_button)
    qtbot.waitUntil(lambda: idle(window) and page.snapshot.get("state") == "stopped", timeout=5000)
    assert not page.active and page.start_button.isVisible() and page.start_button.text() == "开始采样"
    assert page.model.rows[0].read and window.watch_pill.isHidden()  # The values stay.
    assert "变量采样已停止：共" in log(window)
    window._disconnect()
    qtbot.waitUntil(lambda: idle(window) and not window.connected, timeout=5000)


def test_disconnecting_stops_the_watch(qtbot, window):
    page = start_watch(qtbot, window, "g_tick")
    window._disconnect()
    qtbot.waitUntil(lambda: idle(window) and not window.connected, timeout=5000)
    qtbot.waitUntil(lambda: not page.active, timeout=5000)
    assert page.snapshot.get("reason") == "disconnect" and page.state_title.text() == "断开连接时已停止"
    assert window.watch_pill.isHidden()


def test_flashing_pauses_the_watch_until_it_is_continued(qtbot, window, tmp_path):
    page = start_watch(qtbot, window, "g_tick")
    firmware = tmp_path / "app.bin"
    firmware.write_bytes(bytes(range(64)))
    window._choose_firmware(str(firmware))
    qtbot.waitUntil(lambda: window._image is not None and window.program.program_button.isEnabled())
    window._navigate(WATCH)
    window._flash_shortcut()  # F5 on the variable page flashes and stays.
    qtbot.waitUntil(lambda: idle(window) and page.snapshot.get("reason") == "target_written", timeout=15000)
    assert window._current_page() == "watch" and window.program.result.level == "success"
    qtbot.waitUntil(lambda: page.banner.action_button.text() == "继续采样", timeout=5000)
    assert page.banner.title.text() == "固件已写入，采样已暂停"
    assert page.banner.body.text() == "sample.elf 没有变化，变量地址不变，可以直接继续。"
    assert window.watch_pill.text() == "变量采样暂停"
    stream, count = page.stream.id, page.snapshot["samples"]
    click(qtbot, page.banner.action_button)
    qtbot.waitUntil(lambda: idle(window) and page.snapshot.get("state") == "running", timeout=5000)
    assert page.banner.isHidden() and page.stream.id == stream  # The same watch goes on.
    qtbot.waitUntil(lambda: page.snapshot["samples"] > count, timeout=5000)


def test_a_rebuilt_elf_after_flashing_restarts_the_watch_on_new_addresses(qtbot, window, tmp_path):
    elf = tmp_path / "app.elf"
    shutil.copyfile(SAMPLE_ELF, elf)
    page = start_watch(qtbot, window, "g_tick", "g_state.mode", elf=elf)
    first = page.stream.id
    with elf.open("ab") as file:
        file.write(b"\0" * 16)  # Another build: same variables, another file.
    firmware = tmp_path / "app.bin"
    firmware.write_bytes(bytes(range(64)))
    window._choose_firmware(str(firmware))
    qtbot.waitUntil(lambda: window._image is not None and window.program.program_button.isEnabled())
    window._navigate(WATCH)
    window._flash_shortcut()
    qtbot.waitUntil(lambda: page.banner.action_button.text() == "重新解析并开始", timeout=15000)
    assert "app.elf 已重新编译" in page.banner.body.text()
    qtbot.waitUntil(lambda: idle(window), timeout=5000)
    click(qtbot, page.banner.action_button)
    qtbot.waitUntil(lambda: sampling(window) and page.stream.id != first, timeout=15000)
    assert [row.sha for row in page.model.rows] == [page.elf.sha256] * 2
    assert page.banner.isHidden()


def test_a_record_is_written_while_sampling(qtbot, window, watch_dir):
    window._navigate(WATCH)
    page = window.variables
    page.record_button.setChecked(True)
    page = start_watch(qtbot, window, "g_tick", "g_temperature")
    qtbot.waitUntil(lambda: page._record is not None and page._record["rows"] >= 5, timeout=10000)
    click(qtbot, page.stop_button)
    qtbot.waitUntil(lambda: idle(window) and page.record_status.text().startswith("已保存"), timeout=10000)
    path = Path(page.record_path())
    assert path.parent == watch_dir
    with path.open(encoding="utf-8-sig", newline="") as file:
        rows = list(csv.reader(file))
    assert rows[0] == ["seq", "time_s", "wall_time", "cpu", "span_ms", "g_tick", "g_temperature"]
    assert len(rows) >= 6 and [row[0] for row in rows[1:4]] == ["0", "1", "2"]
    meta = json.loads(path.with_name(path.name[: -len(".csv")] + ".watch.json").read_text(encoding="utf-8"))
    assert meta["elf"]["name"] == "sample.elf" and meta["target"] == window._device.get("target")
    assert meta["probe"]["probe_id"] == window._device.get("probe_id")
    assert meta["closed"]["reason"] == "user" and meta["closed"]["samples"] == len(rows) - 1


def test_watch_rows_belong_to_the_project_profile(qtbot, window, tmp_path):
    window._navigate(WATCH)
    page = window.variables
    loaded(qtbot, page)
    page.add_expression("g_tick")
    plot(page, uid_of(page, "g_tick"))
    add_manual(page, 0x20000080, "u16")
    page.interval.setText("50")
    path = tmp_path / "project.json"
    save_profile(str(path), window._profile_data())
    saved = json.loads(path.read_text(encoding="utf-8"))
    assert saved["watch"] == {
        "elf": str(SAMPLE_ELF),
        "interval_ms": 50,
        "items": [
            {"expression": "g_tick", "plot": True},
            {"address": "0x20000080", "kind": "u16", "count": 1, "endian": "little"},
        ],
    }
    page.remove_rows([row.uid for row in page.model.rows])
    page.interval.setText("100")
    assert window._load_profile(str(path))
    qtbot.waitUntil(lambda: all(row.item is not None for row in page.model.rows), timeout=10000)
    assert [row.name for row in page.model.rows] == ["g_tick", "0x20000080"]
    assert page.interval.text() == "50" and page.model.rows[0].slot == 0
    del saved["watch"]  # Saved before the variable page existed: the rows stay.
    path.write_text(json.dumps(saved), encoding="utf-8")
    assert window._load_profile(str(path))
    assert len(page.model.rows) == 2


def test_variable_view_survives_a_restart(qtbot, qapp, tmp_path):
    QStandardPaths.setTestModeEnabled(True)
    settings = tmp_path / "settings.local.json"
    first = MainWindow(demo=True, settings_path=str(settings))
    qtbot.addWidget(first)
    qtbot.waitUntil(lambda: idle(first), timeout=15000)
    first._navigate(WATCH)
    page = first.variables
    add_manual(page, 0x20000078)
    page.hex_button.setChecked(True)
    page.panel_button.setChecked(False)
    page.record_button.setChecked(True)
    first.close()
    saved = json.loads(settings.read_text(encoding="utf-8"))
    assert saved["ui"]["watch"]["record_dir"] == "" and saved["watch"]["items"][0]["address"] == "0x20000078"
    second = MainWindow(demo=True, settings_path=str(settings))
    qtbot.addWidget(second)
    try:
        page = second.variables
        assert second.pages.currentIndex() == WATCH
        assert page.hex_button.isChecked() and not page.panel_button.isChecked() and page.panel.isHidden()
        assert page.record_button.isChecked() and [row.name for row in page.model.rows] == ["0x20000078"]
    finally:
        qtbot.waitUntil(lambda: idle(second), timeout=15000)
        second.close()


def test_an_elf_dropped_on_the_variable_page_names_the_variables(qtbot, window, tmp_path):
    elf = tmp_path / "app.elf"
    shutil.copyfile(SAMPLE_ELF, elf)
    window._navigate(WATCH)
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
            QPointF(point),
            Qt.DropAction.CopyAction,
            mime,
            Qt.MouseButton.LeftButton,
            Qt.KeyboardModifier.NoModifier,
        )
    )
    page = window.variables
    assert page.elf_path() == str(elf) and window.program.path() == ""
    qtbot.waitUntil(lambda: page.elf is not None, timeout=10000)
    assert window._current_page() == "watch"


def test_a_lost_probe_shows_in_the_connection_bar(qtbot, window):
    page = start_watch(qtbot, window, "g_tick")
    stream = page.stream.id
    window._watch_event(
        watch_state(stream, "waiting", "transport_lost", error="USB 传输失败", connected=False)
    )
    assert not window.connected and "变量采样发现探针连接中断：USB 传输失败" in log(window)
    assert page.state_title.text() == "连接中断，等待恢复" and window.watch_pill.text() == "采样等待重连"
