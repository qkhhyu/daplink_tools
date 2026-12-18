"""Probe types in the window: the connection bar, connecting, failures and remembered selections.

Two workers stand in for hardware. The demo worker (``--demo-scenario``) runs the real service and
error events on simulated probes. The offline fixture of docs/probe-api.md (scripts/mock_probe_worker.py)
plays the contract's scenarios, including an older worker without probe types.
"""

import json
import sys
from pathlib import Path

import pytest
from PySide6.QtCore import QStandardPaths, Qt

from daplink_tools.ui import client as client_module
from daplink_tools.ui.main_window import PAGES, MainWindow

MOCK = Path(__file__).resolve().parents[1] / "scripts" / "mock_probe_worker.py"
DEVICE = PAGES.index("device")


def idle(window) -> bool:
    return window.client.ready and not window.client.busy and window._flow is None


@pytest.fixture
def open_window(qtbot, qapp, tmp_path, monkeypatch):
    """A main window on the demo worker, or with ``mock=`` on the offline fixture."""
    windows = []

    def start(scenario: str = "", *, mock: str = "", settings: dict | None = None, wait=True) -> MainWindow:
        QStandardPaths.setTestModeEnabled(True)
        qapp.setStyle("Fusion")
        if mock:
            command = (sys.executable, [str(MOCK), "--scenario", mock])
            monkeypatch.setattr(client_module, "worker_command", lambda *_: command)
        path = tmp_path / f"settings-{len(windows)}.local.json"
        if settings is not None:
            path.write_text(json.dumps(settings), encoding="utf-8")
        window = MainWindow(demo=True, settings_path=str(path), demo_scenario=scenario)
        window.show()
        qtbot.addWidget(window)
        windows.append(window)
        if wait:
            qtbot.waitUntil(lambda: idle(window) and window._discovery_seen is not None, timeout=15000)
        return window

    yield start
    for window in windows:
        qtbot.waitUntil(lambda: window._flow is None and not window.client.busy, timeout=10000)
        window.close()


def items(window) -> list[tuple[str, object, bool]]:
    """Each probe list row: text, key, and whether it can be chosen."""
    box = window.connection.probe
    model = box.model()
    return [(box.itemText(i), box.itemData(i), model.item(i).isEnabled()) for i in range(box.count())]


def choose(window, key: str) -> None:
    box = window.connection.probe
    index = box.findData(key)
    assert index >= 0, key
    box.setCurrentIndex(index)


def requests(window, monkeypatch) -> list[tuple[str, dict]]:
    """Every command the window sends from now on, still sent."""
    sent = []
    submit = window.client.submit
    monkeypatch.setattr(
        window.client,
        "submit",
        lambda command, params=None: sent.append((command, params)) or submit(command, params),
    )
    return sent


def connect(qtbot, window) -> None:
    window._navigate(DEVICE)
    qtbot.mouseClick(window.device.connect_button, Qt.MouseButton.LeftButton)
    qtbot.waitUntil(lambda: idle(window), timeout=10000)


def log(window) -> str:
    return window.console.toPlainText()


# --- demo worker ----------------------------------------------------------------------------------


def test_a_long_entry_ends_in_an_ellipsis_rather_than_being_cut_off(open_window):
    window = open_window()
    box = window.connection.probe
    long = {
        "probe_schema": 2,
        "probes": [
            {
                "id": "jlink:801000001",
                "backend": "pyocd",
                "probe_type": "jlink",
                "serial_number": "801000001",
                "description": "J-Link PLUS Compact with a very long product description " * 2,
                "connectable": True,
            }
        ],
        "drivers": [],
    }
    window.connection.set_discovery(long)
    choose(window, "jlink:801000001")
    shown = box.shown_text()
    assert shown.startswith("J-Link · ") and shown.endswith("…")  # How much fits depends on the font.
    assert box.fontMetrics().horizontalAdvance(shown) < box.width()
    window.connection.set_discovery({"probe_schema": 2, "probes": [], "drivers": []})
    assert box.currentIndex() == -1 and box.shown_text() == "指定探针未连接"


def test_both_types_are_listed_and_a_first_start_takes_the_first(open_window):
    window = open_window()
    rows = items(window)
    assert [key for _, key, _ in rows] == ["cmsisdap:DEMO-CMSIS-DAP-001", "jlink:801000001"]
    assert rows[0][0].startswith("CMSIS-DAP · ") and rows[1][0].startswith("J-Link · ")
    assert all(enabled for _, _, enabled in rows)
    assert window.connection.selected_probe().probe_type == "cmsisdap"
    tip = window.connection.probe.itemData(1, Qt.ItemDataRole.ToolTipRole)
    assert "类型：J-Link" in tip and "序列号：801000001" in tip and "模拟探针" in tip
    assert "发现 2 个探针（CMSIS-DAP 1、J-Link 1）" in log(window)


def test_a_chosen_j_link_is_connected_by_its_identity(qtbot, open_window, monkeypatch):
    window = open_window()
    choose(window, "jlink:801000001")
    sent = requests(window, monkeypatch)
    connect(qtbot, window)
    assert window.connected
    command, params = sent[0]
    assert command == "connect"
    assert (params["backend"], params["probe_type"], params["probe_id"]) == ("pyocd", "jlink", "801000001")
    assert window.device.fields["probe"].text().startswith("J-Link · ")
    assert window.device.fields["probe_id"].text() == "801000001"
    assert window.device.fields["frequency"].toolTip() == "探针没有报告实际使用的时钟，这里是连接时请求的值"
    assert "J-Link 801000001" in window.connection.state.toolTip()
    assert "已连接" in log(window) and "J-Link 801000001" in log(window)


def test_flashing_and_capture_connect_the_chosen_j_link(qtbot, open_window, monkeypatch, tmp_path):
    window = open_window()
    choose(window, "jlink:801000001")
    firmware = tmp_path / "app.bin"
    firmware.write_bytes(bytes(range(64)))
    window._choose_firmware(str(firmware))
    qtbot.waitUntil(lambda: window._image is not None, timeout=10000)
    sent = requests(window, monkeypatch)
    window._flash()
    qtbot.waitUntil(lambda: idle(window) and not window.program.result.isHidden(), timeout=10000)
    assert window.program.result.level == "success", window.program.result.text()
    assert [command for command, _ in sent][:3] == ["connect", "prepare", "execute"]
    assert (sent[0][1]["probe_type"], sent[0][1]["probe_id"]) == ("jlink", "801000001")
    qtbot.mouseClick(window.connection.connect_button, Qt.MouseButton.LeftButton)  # 断开
    qtbot.waitUntil(lambda: idle(window) and not window.connected, timeout=10000)
    sent.clear()
    window._navigate(PAGES.index("rtt"))
    qtbot.mouseClick(window.rtt.start_button, Qt.MouseButton.LeftButton)
    qtbot.waitUntil(lambda: idle(window) and window.rtt.snapshot.get("state") == "running", timeout=15000)
    (connect_command, params), (start_command, _) = sent[:2]
    assert (connect_command, start_command) == ("connect", "rtt_start")
    assert (params["probe_type"], params["probe_id"], params["connect_mode"]) == (
        "jlink",
        "801000001",
        "attach",
    )


def test_the_chosen_type_is_remembered_across_starts(qtbot, open_window):
    first = open_window()
    choose(first, "jlink:801000001")
    first.close()
    saved = json.loads(Path(first._settings_path).read_text(encoding="utf-8"))
    connection = saved["connection"]
    assert (connection["backend"], connection["probe_type"], connection["probe_id"]) == (
        "pyocd",
        "jlink",
        "801000001",
    )
    second = open_window(settings=saved)
    assert second.connection.selected_probe().key == "jlink:801000001"


def test_settings_from_before_probe_types_select_the_cmsis_dap(open_window):
    window = open_window(settings={"version": 1, "connection": {"probe_id": "DEMO-CMSIS-DAP-001"}})
    probe = window.connection.selected_probe()
    assert probe.identity == ("pyocd", "cmsisdap", "DEMO-CMSIS-DAP-001")
    assert window.connection.raw_config()["probe_type"] == "cmsisdap"


def test_a_project_profile_keeps_the_probe_type(qtbot, open_window, tmp_path):
    from daplink_tools.settings import save_profile

    window = open_window()
    choose(window, "jlink:801000001")
    path = tmp_path / "project.json"
    save_profile(str(path), window._profile_data())
    assert json.loads(path.read_text(encoding="utf-8"))["connection"]["probe_type"] == "jlink"
    choose(window, "cmsisdap:DEMO-CMSIS-DAP-001")
    assert window._load_profile(str(path))
    assert window.connection.selected_probe().key == "jlink:801000001" and not window.connected


def test_a_missing_j_link_library_is_shown_and_the_remembered_j_link_waits(qtbot, open_window, monkeypatch):
    settings = {"version": 1, "connection": {"probe_type": "jlink", "probe_id": "801000001"}}
    window = open_window("missing_sdk", settings=settings)
    rows = items(window)
    assert rows[0][1] == "cmsisdap:DEMO-CMSIS-DAP-001" and rows[0][2]
    assert rows[-1][1] is None and not rows[-1][2] and rows[-1][0].startswith("J-Link 未安装")
    # Never another probe in its place, and nothing is sent to the worker for it.
    assert window.connection.probe.currentIndex() == -1
    assert window.connection.probe.placeholderText() == "指定探针未连接"
    assert "J-Link 未安装" in window.connection.missing_reason()
    assert window.connection.state.full_text() == "指定探针未找到"
    assert "J-Link 未安装" in window.connection.state.toolTip()
    sent = requests(window, monkeypatch)
    connect(qtbot, window)
    assert sent == [] and not window.connected
    assert window.device.banner.level == "error" and "J-Link 801000001" in window.device.banner.body.text()
    assert "J-Link 未安装" in log(window)


def test_a_busy_j_link_says_so_and_keeps_the_selection(qtbot, open_window):
    window = open_window("jlink_busy")
    choose(window, "jlink:801000001")
    connect(qtbot, window)
    assert not window.connected
    assert window.device.banner.level == "error" and window.device.banner.title.text() == "探针被占用"
    assert "占用" in window.device.banner.body.text()
    assert window.connection.selected_probe().key == "jlink:801000001"


def test_two_probes_with_one_serial_are_refused_until_one_is_removed(
    qtbot, open_window, monkeypatch, tmp_path
):
    settings = {"version": 1, "connection": {"probe_type": "cmsisdap", "probe_id": "DEMO-CMSIS-DAP-001"}}
    window = open_window("duplicate_serial", settings=settings)
    firmware = tmp_path / "app.bin"
    firmware.write_bytes(b"ABCD")
    window._choose_firmware(str(firmware))
    qtbot.waitUntil(lambda: window._image is not None, timeout=10000)
    rows = items(window)
    duplicate = next(row for row in rows if row[1] == "cmsisdap:DEMO-CMSIS-DAP-001")
    assert duplicate[0].endswith(" · 不能连接") and not duplicate[2]
    # The remembered probe stays chosen, refused; the J-Link that could connect is not taken instead.
    assert window.connection.selected_probe().key == "cmsisdap:DEMO-CMSIS-DAP-001"
    assert window.connection.state.full_text() == "探针不能连接"
    assert "无法确定是哪一台" in window.connection.state.toolTip()
    assert "所选探针当前不能连接" in window.program.hint.text()
    sent = requests(window, monkeypatch)
    connect(qtbot, window)
    assert sent == [] and not window.connected
    assert window.device.banner.level == "error"
    assert "无法确定是哪一台" in window.device.banner.body.text()


def test_a_first_start_skips_a_probe_it_could_not_connect(open_window):
    window = open_window("duplicate_serial")
    assert window.connection.selected_probe().key == "jlink:801000001"


def test_when_every_probe_is_refused_none_is_chosen(qtbot, open_window, monkeypatch):
    window = open_window(mock="duplicate_serial")
    assert [enabled for _, _, enabled in items(window)] == [False]
    assert window.connection.probe.currentIndex() == -1
    assert window.connection.probe.placeholderText() == "没有可连接的探针"
    assert window.connection.state.full_text() == "探针不能连接"
    assert "两台相同完整序列号" in window.connection.state.toolTip()
    sent = requests(window, monkeypatch)
    connect(qtbot, window)
    assert sent == [] and "两台相同完整序列号" in window.device.banner.body.text()


# --- offline fixture of the interface contract ---------------------------------------------------


def test_one_serial_on_two_types_connects_the_one_chosen(qtbot, open_window, monkeypatch):
    window = open_window(mock="same_serial")
    assert [key for _, key, _ in items(window)] == ["cmsisdap:123456789", "jlink:123456789"]
    for key, probe_type in (("jlink:123456789", "jlink"), ("cmsisdap:123456789", "cmsisdap")):
        choose(window, key)
        sent = requests(window, monkeypatch)
        connect(qtbot, window)
        assert window.connected and sent[0][0] == "connect"
        assert (sent[0][1]["probe_type"], sent[0][1]["probe_id"]) == (probe_type, "123456789")
        assert window._device["probe_type"] == probe_type
        qtbot.mouseClick(window.connection.connect_button, Qt.MouseButton.LeftButton)  # 断开
        qtbot.waitUntil(lambda: idle(window) and not window.connected, timeout=10000)


def test_a_probe_gone_since_the_list_was_made_is_not_replaced(qtbot, open_window, monkeypatch):
    window = open_window(mock="mixed")
    gone = {
        "probe_schema": 2,
        "backend": "pyocd",
        "probes": [
            {
                "id": "jlink:999",
                "backend": "pyocd",
                "probe_type": "jlink",
                "serial_number": "999",
                "description": "Unplugged",
                "connectable": True,
                "simulated": True,
            }
        ],
        "drivers": [],
        "targets": [],
    }
    window.connection.set_discovery(gone)  # As listed before it was unplugged.
    choose(window, "jlink:999")
    sent = requests(window, monkeypatch)
    connect(qtbot, window)
    assert window.device.banner.title.text() == "未找到探针" and not window.connected
    # The list is searched again quietly; the probe stays wanted and missing, nothing is substituted.
    qtbot.waitUntil(lambda: [command for command, _ in sent] == ["connect", "discover"] and idle(window))
    assert window.connection.probe.currentIndex() == -1
    assert window.connection.missing_probe_id() == "J-Link 999"
    assert window.device.banner.title.text() == "未找到探针"


def test_with_no_probe_a_remembered_one_stays_missing(open_window):
    settings = {"version": 1, "connection": {"probe_type": "jlink", "probe_id": "123456789"}}
    window = open_window(mock="not_found", settings=settings)
    assert window.connection.probe.count() == 0 and window.connection.missing_probe_id() == "J-Link 123456789"
    assert "未发现探针" in log(window)


def test_an_older_worker_gets_older_requests_and_no_j_link(qtbot, open_window, monkeypatch):
    settings = {"version": 1, "connection": {"probe_type": "jlink", "probe_id": "123456789"}}
    window = open_window(mock="legacy", settings=settings)
    assert [key for _, key, _ in items(window)] == ["cmsisdap:DEMO-CMSIS-DAP-001"]
    assert "当前后端不区分探针类型" in log(window)
    assert "当前后端只支持 CMSIS-DAP" in window.connection.missing_reason()
    sent = requests(window, monkeypatch)
    connect(qtbot, window)
    assert sent == [] and not window.connected  # The J-Link is never asked of it.
    choose(window, "cmsisdap:DEMO-CMSIS-DAP-001")
    connect(qtbot, window)
    assert window.connected
    command, params = sent[0]
    assert command == "connect" and params["probe_id"] == "DEMO-CMSIS-DAP-001"
    assert "backend" not in params and "probe_type" not in params
    assert window.device.fields["probe"].text().startswith("CMSIS-DAP · ")
    assert window.device.fields["probe"].toolTip() == ""  # It reports no transports.


def test_the_error_code_arrives_before_the_failure(qtbot, open_window):
    window = open_window(mock="jlink_busy")
    seen = []
    window.client.error_detail.connect(lambda command, event: seen.append(("detail", command, event["code"])))
    window.client.failed.connect(
        lambda command, message, cancelled: seen.append(("failed", command, message))
    )
    params = {"backend": "pyocd", "probe_type": "jlink", "probe_id": "123456789", "target": "nrf54l"}
    assert window.client.submit("connect", params)
    qtbot.waitUntil(lambda: len(seen) == 2, timeout=10000)
    assert seen == [
        ("detail", "connect", "PROBE_BUSY"),
        ("failed", "connect", "J-Link 被其它程序占用（离线示例）"),
    ]
