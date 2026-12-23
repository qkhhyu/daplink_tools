"""Automatic verification on the program page (docs/flow-api.md#界面): the panel alone, then in the window."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from PySide6.QtCore import QStandardPaths

from daplink_tools.core.models import ToolError
from daplink_tools.settings import load_profile, save_profile
from daplink_tools.ui.flow_panel import FlowPanel, new_flow, resolve, step_detail, unescape
from daplink_tools.ui.main_window import PAGES, MainWindow

ROOT = Path(__file__).resolve().parents[1]
ELF = ROOT / "examples" / "sample-firmware" / "sample.elf"
IMAGES = [{"path": "C:/fw/app.hex", "base_address": None}]


@pytest.fixture
def panel(qtbot, qapp, tmp_path):
    qapp.setStyle("Fusion")
    images: list[dict] = []
    widget = FlowPanel(lambda: list(images), str(tmp_path / "reports"))
    widget.test_images = images
    qtbot.addWidget(widget)
    widget.show()
    return widget


def keys(panel) -> list:
    return [panel.items.item(row).data(256) for row in range(panel.items.count())]


def select(panel, key: tuple) -> None:
    row = keys(panel).index(key)
    panel.items.setCurrentRow(row)


def test_a_new_flow_flashes_the_program_page_images_and_waits_for_the_boot_banner(panel):
    assert panel.draft() is None and panel.editors.currentWidget() is panel.empty
    assert not panel.run_button.isEnabled()
    panel._new_flow()
    assert panel.picker.currentText() == "启动检查" and panel.run_button.isEnabled()
    texts = [panel.items.item(row).text() for row in range(panel.items.count())]
    assert texts == [
        "流程",
        "设置与失败条件",
        "数据来源",
        "rtt（RTT）",
        "步骤",
        "1. 烧录（烧录页的镜像）",
        "2. 等待 RTT：Booting",
    ]
    with pytest.raises(ToolError, match="请先在烧录页选择固件"):
        resolve(panel.draft(), [])
    panel.test_images.extend(IMAGES)
    flow = resolve(panel.draft(), panel.images())
    assert (
        flow["steps"][0]["files"] == [{"path": "C:/fw/app.hex"}]
        and "use_program_images" not in flow["steps"][0]
    )
    assert panel.draft()["steps"][0]["use_program_images"] is True  # The draft keeps the choice.
    params = panel.run_params()
    assert params["report_dir"].endswith("reports") and params["flow"]["name"] == "启动检查"


def test_steps_are_edited_with_forms_and_keep_what_the_form_does_not_show(panel, qtbot):
    panel._new_flow()
    select(panel, ("step", 1))
    form = panel.step_form
    assert panel.editors.currentWidget() is form and form.match_text.text() == "Booting"
    form.match_kind.setCurrentIndex(1)
    form.match_text.setText(r"^ok (\d+)")
    form.time.setValue(2.5)
    form.channel.setText("0")
    step = panel.draft()["steps"][1]
    assert step["match"] == {"regex": r"^ok (\d+)"} and step["timeout_ms"] == 2500 and step["channel"] == 0
    assert panel.items.item(keys(panel).index(("step", 1))).text() == r"2. 等待 RTT 0：^ok (\d+)"
    panel._add_step("send")  # After the selected step.
    assert panel.selected() == ("step", 2)
    form.send_text.setText(r"selftest\r\n")
    assert panel.draft()["steps"][2]["text"] == "selftest\r\n"
    form.send_mode.setCurrentIndex(1)
    form.send_text.setText("01 0a ff")
    assert panel.draft()["steps"][2] == {"type": "send", "source": "rtt", "hex": "01 0a ff"}
    panel._move(-1)
    assert [s["type"] for s in panel.draft()["steps"]] == ["program", "send", "wait"]
    assert panel.selected() == ("step", 1)
    panel._remove()
    assert [s["type"] for s in panel.draft()["steps"]] == ["program", "wait"]
    select(panel, ("step", 0))
    panel.step_form.use_images.setChecked(False)
    panel.step_form.files.setPlainText("C:/fw/a.hex\nC:/fw/b.bin@0x10000")
    assert panel.draft()["steps"][0]["files"] == [
        {"path": "C:/fw/a.hex"},
        {"path": "C:/fw/b.bin", "base_address": "0x10000"},
    ]
    assert "use_program_images" not in panel.draft()["steps"][0]
    flow = resolve(panel.draft(), [])
    assert flow["steps"][0]["files"][1]["base_address"] == 0x10000


def test_sources_are_renamed_everywhere_and_bad_names_refused(panel):
    panel._new_flow()
    panel._add_source("serial")
    assert panel.selected() == ("source", "uart")
    form = panel.source_form
    assert form.port_value() == "probe" and form.baud.currentText() == "115200"
    form.baud.setEditText("921600")
    form.edited()
    assert panel.draft()["sources"]["uart"]["baudrate"] == 921600
    select(panel, ("source", "rtt"))
    form.name.setText("log")
    form.edited()
    assert list(panel.draft()["sources"]) == ["log", "uart"]
    assert panel.draft()["steps"][1]["source"] == "log" and panel.selected() == ("source", "log")
    form.name.setText("Bad Name")
    form.edited()
    assert "来源名称无效" in panel.banner.text() and list(panel.draft()["sources"]) == ["log", "uart"]
    assert not panel.add_source_button.menu().actions()[0].isEnabled()  # One RTT source at most.


def test_an_invalid_flow_points_at_the_part_to_fix(panel):
    panel._new_flow()
    panel.test_images.extend(IMAGES)
    select(panel, ("step", 1))
    panel.step_form.match_kind.setCurrentIndex(1)
    panel.step_form.match_text.setText("(unclosed")
    select(panel, ("settings",))
    assert panel.run_params() is None
    assert "steps[1].match.regex" in panel.banner.text() and panel.selected() == ("step", 1)


def test_flows_go_into_the_project_and_to_files_and_back(panel, tmp_path):
    panel._new_flow()
    panel._new_flow()
    assert [panel.picker.itemText(i) for i in range(2)] == ["启动检查", "启动检查 2"]
    data = panel.config_data()
    panel.apply_config(data, str(tmp_path))
    assert panel.drafts == data and panel.bases == [str(tmp_path)] * 2
    panel.test_images.extend(IMAGES)
    path = tmp_path / "boot.json"
    assert panel.export_file(str(path), resolve(panel.draft(), panel.images()))
    exported = json.loads(path.read_text(encoding="utf-8"))
    assert exported["steps"][0]["files"] == [{"path": "C:/fw/app.hex"}]
    assert panel.import_file(str(path)) and len(panel.drafts) == 3 and panel.bases[2] == str(tmp_path)
    broken = tmp_path / "broken.json"
    broken.write_text(json.dumps({**new_flow(), "steps": []}), encoding="utf-8")
    assert not panel.import_file(str(broken)) and "流程文件无效" in panel.banner.text()
    panel._delete_flow()
    assert len(panel.drafts) == 2


def test_flow_files_name_their_files_relative_to_themselves(panel, tmp_path):
    flow = new_flow("板级检查")
    flow["sources"]["rtt"]["elf"] = "build/app.elf"  # Typed relative: read from where the draft came from
    flow["steps"][0] = {"type": "program", "files": [{"path": str(tmp_path / "build" / "app.hex")}]}
    panel.add_draft(flow, str(tmp_path))
    data = panel.config_data()  # Absolute: the window makes them relative to the project when it saves
    assert data[0]["sources"]["rtt"]["elf"] == str(tmp_path / "build" / "app.elf")
    assert panel.drafts[0]["sources"]["rtt"]["elf"] == "build/app.elf"
    path = tmp_path / "flows" / "check.json"
    path.parent.mkdir()
    assert panel.export_file(str(path), resolve(panel.absolute_draft(0), panel.images()))
    exported = json.loads(path.read_text(encoding="utf-8"))
    assert exported["steps"][0]["files"] == [{"path": "../build/app.hex"}]
    assert exported["sources"]["rtt"]["elf"] == "../build/app.elf"
    moved = tmp_path / "moved"  # The folder moved with the files: the command line reads them from there
    (moved / "flows").mkdir(parents=True)
    (moved / "flows" / "check.json").write_bytes(path.read_bytes())
    assert panel.import_file(str(moved / "flows" / "check.json"))
    imported = panel.drafts[-1]
    assert imported["steps"][0]["files"] == [{"path": str(moved / "build" / "app.hex")}]
    assert imported["sources"]["rtt"]["elf"] == str(moved / "build" / "app.elf")
    assert panel.bases[-1] == str(moved / "flows")


def test_step_details_say_what_happened():
    report = json.loads((ROOT / "examples" / "flow-api.json").read_text(encoding="utf-8"))["flow_run"]
    failed = report["report_failed"]["steps"][4]
    text = step_detail(failed)
    assert "步骤失败条件“[1-9]\\d* failed”满足：selftest: 2 passed, 1 failed" in text
    assert "匹配：[UART] Demo boot 3" in step_detail(report["report_passed"]["steps"][2])
    assert "分组：3" in step_detail(report["report_passed"]["steps"][2])
    timeout = {
        "status": "failed",
        "duration_ms": 500,
        "detail": {"last_lines": {"rtt": [{"text": "[INF] tick"}], "uart": []}},
    }
    assert "rtt 最后的输出：\n  [INF] tick" in step_detail(timeout) and "uart 没有新的输出" in step_detail(
        timeout
    )
    assert unescape(r"a\r\n\t\\\x41") == "a\r\n\t\\A"


# --- in the main window, with the demo worker ----------------------------------------------------


def idle(window) -> bool:
    return window.client.ready and not window.client.busy and window._flow is None


@pytest.fixture
def window(qtbot, qapp, tmp_path):
    QStandardPaths.setTestModeEnabled(True)
    qapp.setStyle("Fusion")
    widget = MainWindow(demo=True, settings_path=str(tmp_path / "settings.local.json"))
    widget.program.flows.report_dir = str(tmp_path / "reports")  # Never the checkout's own folder.
    widget.show()
    qtbot.addWidget(widget)
    qtbot.waitUntil(lambda: idle(widget) and widget.connection.probe_count() == 2, timeout=15000)
    yield widget
    qtbot.waitUntil(lambda: not widget.client.busy and widget._flow is None, timeout=20000)
    widget._closing = True
    widget.close()


def demo_flow(**changes) -> dict:
    flow = new_flow("模拟启动")
    flow["steps"] = [
        {"type": "program", "use_program_images": True, "run_after": True},
        {"type": "wait", "source": "rtt", "match": {"contains": "RTT ready"}, "timeout_ms": 10000},
        {"type": "send", "source": "rtt", "text": "ping\n"},
        {"type": "wait", "source": "rtt", "match": {"contains": "[ECHO] ping"}, "timeout_ms": 3000},
    ]
    flow.update(changes)
    return flow


def open_flows(qtbot, window, flow: dict):
    window._navigate(0)
    window.program.set_mode(1)
    flows = window.program.flows
    flows.add_draft(flow)
    window._choose_firmware(str(ELF))
    qtbot.waitUntil(lambda: window._image is not None, timeout=10000)
    return flows


def test_a_flow_runs_from_the_program_page_and_reports_each_step(qtbot, window, tmp_path):
    flows = open_flows(qtbot, window, demo_flow())
    assert window.program.title.text() == "自动验证" and not window.program.footer.isVisible()
    events = []
    window.client.flow_event.connect(events.append)
    window._flash_shortcut()  # F5 runs the flow shown.
    assert flows.running and not flows.run_button.isEnabled() and flows.cancel_button.isVisible()
    qtbot.waitUntil(lambda: idle(window), timeout=30000)
    assert not flows.running and flows.result_pill.text() == "通过"
    assert [e["status"] for e in events if e["index"] == 0] == ["running", "passed"]
    texts = [flows.items.item(row).text() for row in range(flows.items.count())]
    assert texts[5].startswith("1. 烧录（烧录页的镜像）  ·  通过") and "通过" in texts[-1]
    reports = sorted((tmp_path / "reports").glob("flow-*.json"))
    reports = [path for path in reports if not path.name.endswith(".snapshot.json")]
    assert len(reports) == 1 and reports[0].name in flows.result_text.text()
    report = json.loads(reports[0].read_text(encoding="utf-8"))
    assert report["result"] == "passed" and report["steps"][0]["detail"]["files"][0]["path"] == str(ELF)
    log = window.console.toPlainText()
    assert (
        "开始自动验证：模拟启动（4 个步骤）" in log
        and "#1 通过  烧录 sample.elf" in log
        and "结果：通过" in log
    )
    select(flows, ("step", 3))
    assert flows.last_run.isVisible() and "匹配：[ECHO] ping" in flows.last_text.toPlainText()
    assert window.connected  # The flow connected first, as flashing does.


def test_a_failing_flow_keeps_a_snapshot_for_the_diagnostics_page(qtbot, window):
    flow = demo_flow()
    flow["steps"][1] = {"type": "wait", "source": "rtt", "match": {"contains": "never"}, "timeout_ms": 600}
    flows = open_flows(qtbot, window, flow)
    flows._run()
    qtbot.waitUntil(lambda: idle(window), timeout=30000)
    assert flows.result_pill.text() == "失败" and "第 2 步" in flows.result_text.text()
    assert "FLOW_MATCH_TIMEOUT" in flows.result_text.text() and flows.open_snapshot.isVisible()
    texts = [flows.items.item(row).text() for row in range(flows.items.count())]
    assert "失败" in texts[6] and "跳过" in texts[7]
    select(flows, ("step", 1))
    assert "rtt 最后的输出" in flows.last_text.toPlainText()
    flows._snapshot()
    assert window._current_page() == "diagnostics"
    qtbot.waitUntil(lambda: "已打开快照" in window.console.toPlainText(), timeout=10000)


def test_a_running_flow_can_be_cancelled_and_one_that_cannot_start_says_why(qtbot, window, monkeypatch):
    flow = demo_flow()
    flow["steps"][1] = {"type": "wait", "source": "rtt", "match": {"contains": "never"}, "timeout_ms": 60000}
    flows = open_flows(qtbot, window, flow)
    events = []
    window.client.flow_event.connect(events.append)
    flows._run()
    qtbot.waitUntil(lambda: any(e["index"] == 1 and e["status"] == "running" for e in events), timeout=15000)
    flows.cancel_button.click()
    qtbot.waitUntil(lambda: idle(window), timeout=15000)
    assert flows.result_pill.text() == "已取消" and not flows.running
    window._set_images([])  # No images any more: the flow cannot be resolved.
    flows._run()
    assert "请先在烧录页选择固件" in flows.banner.text() and window._flow is None
    window._choose_firmware(str(ELF))
    qtbot.waitUntil(lambda: window._image is not None, timeout=10000)
    monkeypatch.setattr(
        window.connection, "connect_params", lambda: (_ for _ in ()).throw(ToolError("没有探针"))
    )
    window._disconnect()
    qtbot.waitUntil(lambda: idle(window) and not window.connected, timeout=10000)
    flows._run()
    qtbot.waitUntil(lambda: idle(window), timeout=10000)
    assert not flows.running and flows.result_pill.text() == "没有运行"
    assert flows.banner.title.text() == "无法连接" and "没有探针" in flows.banner.body.text()


def test_flows_are_saved_with_the_project_and_the_mode_with_the_window(qtbot, window, tmp_path):
    flows = open_flows(qtbot, window, demo_flow())
    path = tmp_path / "project.json"
    save_profile(str(path), window._profile_data())
    assert load_profile(str(path))["flows"][0]["steps"][0]["use_program_images"] is True
    flows._delete_flow()
    assert flows.drafts == []
    assert window._load_profile(str(path))
    assert [d["name"] for d in flows.drafts] == ["模拟启动"] and flows.bases == [str(tmp_path)]
    window._save_settings()
    ui = json.loads((tmp_path / "settings.local.json").read_text(encoding="utf-8"))["ui"]
    assert ui["program_mode"] == 1 and ui["flows"]["report_dir"] == str(tmp_path / "reports")
    other = MainWindow(demo=True, settings_path=str(tmp_path / "settings.local.json"))
    qtbot.addWidget(other)
    try:
        assert other.program.mode == 1 and other.program.flows.report_dir == str(tmp_path / "reports")
        assert [d["name"] for d in other.program.flows.drafts] == ["模拟启动"]
    finally:
        qtbot.waitUntil(lambda: other.client.ready, timeout=15000)
        other._closing = True
        other.close()


def test_the_gdb_service_holds_flows_back(qtbot, window, monkeypatch):
    monkeypatch.setattr(window, "confirm_gdb_clients", lambda action: True)
    flows = open_flows(qtbot, window, demo_flow())
    window._connect_clicked()
    qtbot.waitUntil(lambda: idle(window) and window.connected, timeout=10000)
    window._gdb_start({"port": 0, "local_only": True})
    qtbot.waitUntil(lambda: idle(window) and window.gdb_owned, timeout=10000)
    assert not flows.run_button.isEnabled() and "GDB 服务" in flows.run_button.toolTip()
    window._gdb_stop()
    qtbot.waitUntil(lambda: idle(window) and not window.gdb_owned, timeout=10000)
    assert flows.run_button.isEnabled()
    assert PAGES[0] == "program"
