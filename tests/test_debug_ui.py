"""The device page's debug service (docs/debug-api.md#界面): the card alone, then the main window."""

from __future__ import annotations

import json
import socket

import pytest
from PySide6.QtCore import QStandardPaths, Qt
from PySide6.QtGui import QGuiApplication

from daplink_tools.core.models import ToolError
from daplink_tools.settings import save_profile
from daplink_tools.ui.debug_panel import GdbCard, OpenOcdConsole, cortex_debug, local_clock
from daplink_tools.ui.main_window import PAGES, MainWindow

DEVICE = PAGES.index("device")


@pytest.fixture
def card(qtbot, qapp):
    qapp.setStyle("Fusion")
    widget = GdbCard()
    qtbot.addWidget(widget)
    widget.show()
    return widget


def snapshot(**changes) -> dict:
    data = {
        "state": "listening",
        "backend": "pyocd",
        "port": 3333,
        "address": "127.0.0.1",
        "clients": [],
        "sessions": 0,
        "started_at": "2026-12-22T07:00:00.000+00:00",
        "reason": "user",
        "error": "",
        "owner": "gdb",
    }
    data.update(changes)
    return data


def test_the_port_is_checked_before_anything_is_sent(card):
    sent = []
    card.start_requested.connect(sent.append)
    for text in ("", "abc", "80", "65536", "-1"):
        card.port.setText(text)
        with pytest.raises(ToolError):
            card.params()
    card.port.setText("80")
    card._toggle()
    assert sent == [] and "1024–65535" in card.status.text()
    card.port.setText("0")
    assert card.command.text() == "target extended-remote localhost:<启动后显示>"
    assert not card.copy_command.isEnabled()
    card._toggle()
    card.port.setText("3335")
    card.local_only.setChecked(False)
    card._toggle()
    assert sent == [{"port": 0, "local_only": True}, {"port": 3335, "local_only": False}]


def test_the_card_follows_the_service(card):
    stopped = []
    card.stop_requested.connect(lambda: stopped.append(True))
    card.set_snapshot(snapshot(port=50123))
    assert card.running and card.start_button.text() == "停止 GDB 服务"
    assert not card.port.isEnabled() and not card.local_only.isEnabled()
    assert card.state_pill.text() == "监听中"
    assert card.command.text() == "target extended-remote localhost:50123"  # The real port, not the field.
    assert "等待 GDB 连接" in card.status.text()
    since = "2026-12-22T07:00:05.000+00:00"
    clients = [{"peer": "127.0.0.1:50211", "since": since}, {"peer": None, "since": "2026-12-22T07:00:06Z"}]
    card.set_snapshot(snapshot(state="attached", clients=clients, sessions=2))
    assert card.state_pill.text() == "2 个 GDB 已连接"
    assert "127.0.0.1:50211（" in card.status.text() and "客户端（" in card.status.text()
    assert local_clock(since) in card.status.text()
    card._toggle()
    assert stopped == [True]
    card.set_snapshot({"state": "error", "owner": "tool", "reason": "server_exit", "error": ""})
    assert not card.running and card.port.isEnabled()
    assert card.status.text() == "GDB 服务意外结束" and card.state_pill.text() == "已结束"
    card.set_snapshot({"state": "stopped", "owner": "tool", "reason": "disconnect"})
    assert card.status.text() == "目标已断开，GDB 服务已停止"


def test_the_connection_snippets_copy_what_a_debugger_needs(card):
    card.set_executable("C:\\work\\build\\zephyr\\zephyr.elf")
    card.port.setText("3340")
    card.copy_launch.click()
    config = json.loads(QGuiApplication.clipboard().text())
    assert config["gdbTarget"] == "localhost:3340" and config["servertype"] == "external"
    assert config["executable"] == "C:/work/build/zephyr/zephyr.elf"
    assert card.copy_launch.text() == "已复制"
    card.copy_command.click()
    assert QGuiApplication.clipboard().text() == "target extended-remote localhost:3340"
    card.set_executable("C:/work/app.hex")  # Not something GDB can load symbols from.
    assert "${workspaceFolder}" in json.loads(cortex_debug(3333, card.executable))["executable"]
    # A merged HEX on the program page: the terminal's ELF is the one with the symbols.
    card.set_executable("C:/work/build/merged.hex", "C:\\work\\build\\app\\zephyr\\zephyr.elf")
    assert card.executable == "C:/work/build/app/zephyr/zephyr.elf"


def test_the_settings_go_into_the_project_and_back(card, qtbot):
    card.port.setText("3400")
    card.local_only.setChecked(False)
    data = card.config_data()
    assert data == {"gdb_port": "3400", "gdb_local_only": False}
    other = GdbCard()
    qtbot.addWidget(other)
    other.apply_config(data)
    assert other.port.text() == "3400" and not other.local_only.isChecked()
    other.apply_config({"gdb_port": True, "gdb_local_only": "yes"})  # Ignored, not shown as "True".
    assert other.port.text() == "3400" and not other.local_only.isChecked()


def test_the_console_keeps_a_history_and_shows_results(qtbot, qapp):
    console = OpenOcdConsole()
    qtbot.addWidget(console)
    sent = []
    console.command_requested.connect(sent.append)
    for command in ("flash banks", "reg pc", "reg pc"):
        console.input.setText(command)
        console._send()
    assert sent == ["flash banks", "reg pc", "reg pc"] and console.history == ["flash banks", "reg pc"]
    qtbot.keyClick(console.input, Qt.Key.Key_Up)
    assert console.input.text() == "reg pc"
    qtbot.keyClick(console.input, Qt.Key.Key_Up)
    assert console.input.text() == "flash banks"
    qtbot.keyClick(console.input, Qt.Key.Key_Down)
    qtbot.keyClick(console.input, Qt.Key.Key_Down)
    assert console.input.text() == ""
    console.add_output({"lines": [{"time": "", "text": "Info : halted"}], "dropped": 3})
    console.command_done({"command": "reg pc", "code": 1, "output": "invalid command\n"})
    text = console.output.toPlainText()
    assert "> flash banks" in text and "Info : halted" in text and "跳过 3 行" in text
    assert text.endswith("invalid command\n（命令返回错误）")
    console.set_enabled(False)
    console.input.setText("reset")
    console._send()
    assert sent[-1] == "reg pc"  # Nothing is sent while the console is disabled.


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
    widget._closing = True  # No question about attached clients while the test ends.
    widget.close()


def connect(qtbot, window) -> None:
    window._connect_clicked()
    qtbot.waitUntil(lambda: idle(window) and window.connected, timeout=10000)


def gdb_packet(sock: socket.socket, payload: bytes) -> bytes:
    checksum = sum(payload) & 0xFF
    sock.sendall(b"$" + payload + b"#" + f"{checksum:02x}".encode())
    buffer = b""
    while b"#" not in buffer.split(b"$", 1)[-1] or len(buffer.split(b"#")[-1]) < 2:
        chunk = sock.recv(4096)
        if not chunk:
            break
        buffer += chunk
    sock.sendall(b"+")
    return buffer


def test_the_gdb_service_takes_the_target_and_gives_it_back(qtbot, window, monkeypatch):
    asked = []
    monkeypatch.setattr(window, "confirm_gdb_takeover", lambda busy: asked.append(busy) or True)
    monkeypatch.setattr(window, "confirm_gdb_clients", lambda action: asked.append(action) or True)
    debug = window.device.debug
    assert (
        not debug.start_button.isEnabled() and debug.start_button.toolTip() == "连接目标后才能启动 GDB 服务"
    )
    connect(qtbot, window)
    assert debug.start_button.isEnabled()
    window._navigate(PAGES.index("program"))
    window._rtt_start()
    qtbot.waitUntil(lambda: idle(window) and window.rtt.snapshot.get("enabled"), timeout=10000)

    window._gdb_start({"port": 0, "local_only": True})
    qtbot.waitUntil(lambda: idle(window) and window.gdb_owned, timeout=10000)
    assert asked == [["RTT 采集"]]  # Asked first, then RTT stopped before the service started.
    assert not window.rtt.snapshot.get("enabled")
    port = window._gdb["port"]
    assert port and window._gdb["state"] == "listening" and debug.running
    assert window.gdb_banner_box.isVisible() and "GDB 服务正在使用目标" in window.gdb_banner.title.text()
    assert window.gdb_pill.isVisible() and window.gdb_pill.text() == f"GDB 服务 · {port}"
    window._navigate(PAGES.index("device"))  # The service's own card is there: no banner.
    assert not window.gdb_banner_box.isVisible() and window.gdb_pill.isVisible()
    window._navigate(PAGES.index("program"))
    assert window.gdb_banner_box.isVisible()
    assert "GDB 服务已启动" in window.console.toPlainText()
    for widget in (
        window.program.program_button,
        window.memory.read_button,
        window.erase.erase_all_button,
        window.device.refresh_button,
        *window.device.controls,
    ):
        assert not widget.isEnabled(), widget
    assert debug.start_button.isEnabled() and debug.start_button.text() == "停止 GDB 服务"

    with socket.create_connection(("127.0.0.1", port), timeout=5) as client:
        qtbot.waitUntil(lambda: window._gdb.get("state") == "attached", timeout=5000)
        assert window.gdb_pill.text() == f"GDB 已连接 · {port}"
        assert "已连接" in window.gdb_banner.body.text()
        reply = gdb_packet(client, b"?")
        assert b"$S05" in reply or b"$T05" in reply  # Halted when the client connected.
        window._disconnect()  # The worker ends the service with the connection: ask first.
        assert asked[-1] == "断开连接"
        qtbot.waitUntil(lambda: idle(window) and not window.connected, timeout=10000)
    assert not window.gdb_owned and not window.gdb_banner_box.isVisible() and not window.gdb_pill.isVisible()
    assert debug.status.text() == "目标已断开，GDB 服务已停止"
    assert "GDB 服务已随连接一起停止" in window.console.toPlainText()


def test_stopping_reports_the_target_state_and_unlocks_the_pages(qtbot, window, monkeypatch):
    monkeypatch.setattr(window, "confirm_gdb_clients", lambda action: True)
    connect(qtbot, window)
    window._gdb_start({"port": 0, "local_only": True})
    qtbot.waitUntil(lambda: idle(window) and window.gdb_owned, timeout=10000)
    port = window._gdb["port"]
    with socket.create_connection(("127.0.0.1", port), timeout=5):
        qtbot.waitUntil(lambda: window._gdb.get("state") == "attached", timeout=5000)
    qtbot.waitUntil(lambda: window._gdb.get("state") == "listening", timeout=5000)
    assert "GDB 客户端已断开；目标恢复运行" in window.console.toPlainText()
    window._gdb_stop()
    qtbot.waitUntil(lambda: idle(window) and not window.gdb_owned, timeout=10000)
    assert window.connected and window.program.program_button.isEnabled() is False  # No image chosen.
    assert window.memory.read_button.isEnabled() and window.device.refresh_button.isEnabled()
    log = window.console.toPlainText()
    assert "GDB 服务已停止，目标交还本工具" in log
    assert window.device.debug.start_button.text() == "启动 GDB 服务"
    window._gdb_start({"port": port, "local_only": True})  # The same port again, at once.
    qtbot.waitUntil(lambda: idle(window) and window.gdb_owned, timeout=10000)
    assert window._gdb["port"] == port
    window._gdb_stop()
    qtbot.waitUntil(lambda: idle(window) and not window.gdb_owned, timeout=10000)


def test_a_taken_port_or_a_declined_question_starts_nothing(qtbot, window, monkeypatch):
    connect(qtbot, window)
    window._rtt_start()
    qtbot.waitUntil(lambda: idle(window) and window.rtt.snapshot.get("enabled"), timeout=10000)
    monkeypatch.setattr(window, "confirm_gdb_takeover", lambda busy: False)
    window._gdb_start({"port": 0, "local_only": True})
    assert window._flow is None and window.rtt.snapshot.get("enabled")  # Nothing stopped.
    window._rtt_command("rtt_stop")
    qtbot.waitUntil(lambda: idle(window) and not window.rtt.snapshot.get("enabled"), timeout=10000)
    holder = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    holder.bind(("127.0.0.1", 0))
    holder.listen(1)
    try:
        window._gdb_start({"port": holder.getsockname()[1], "local_only": True})
        qtbot.waitUntil(lambda: idle(window), timeout=10000)
    finally:
        holder.close()
    assert not window.gdb_owned and window.connected
    assert window.device.banner.title.text() == "无法启动 GDB 服务"
    assert "已被其它程序占用" in window.device.banner.body.text()


def test_the_debug_settings_are_part_of_the_project(qtbot, window, tmp_path):
    window.device.debug.port.setText("3402")
    window.device.debug.local_only.setChecked(False)
    path = tmp_path / "project.json"
    save_profile(str(path), window._profile_data())
    assert json.loads(path.read_text(encoding="utf-8"))["debug"] == {
        "gdb_port": "3402",
        "gdb_local_only": False,
    }
    window.device.debug.port.setText("3333")
    window.device.debug.local_only.setChecked(True)
    assert window._load_profile(str(path))
    assert window.device.debug.port.text() == "3402" and not window.device.debug.local_only.isChecked()


def test_the_cortex_debug_snippet_follows_the_terminal_elf(window, tmp_path):
    assert not window.program.path()
    elf = tmp_path / "build" / "app" / "zephyr" / "zephyr.elf"
    window.rtt.elf.setText(str(elf))  # Without another action that refreshes the window.
    assert window.device.debug.executable == str(elf).replace("\\", "/")
    window.rtt.elf.setText("")
    assert window.device.debug.executable == ""


# --- the OpenOCD backend in the window (docs/debug-api.md#界面) ------------------------------------------


def choose_openocd(bar) -> None:
    bar.backend.setCurrentIndex(bar.backend.findData("openocd"))


def test_the_backend_choice_and_openocd_settings_stay_on_this_computer(qtbot, window, tmp_path):
    bar = window.connection
    assert not bar.backend_pill.isVisible() and bar.backend.currentData() == "pyocd"
    assert bar.pack.isEnabled() and bar.pack_browse.isEnabled()
    choose_openocd(bar)
    assert bar.backend_pill.isVisible() and not bar.openocd_box.isHidden()
    assert bar.openocd_status.text() == "已找到 OpenOCD 0.12.0：模拟进程，不访问硬件"
    assert not bar.pack.isEnabled() and not bar.pack_browse.isEnabled()  # OpenOCD has no CMSIS-Pack.
    assert "CMSIS-Pack" in bar.pack.toolTip()
    bar.openocd_executable.setText("D:/tools/openocd/bin/openocd.exe")
    bar.openocd_interface.setText("C:/boards/my-cmsis-dap.cfg")  # Absolute: this computer only.
    bar.openocd_target.setText("target/nordic/nrf54l.cfg")
    bar.openocd_commands.setPlainText("adapter speed 1000\n\n  transport select swd  \n")
    request = bar.connect_params()
    assert request["backend"] == "openocd" and request["openocd"] == {
        "executable": "D:/tools/openocd/bin/openocd.exe",
        "interface": "C:/boards/my-cmsis-dap.cfg",
        "target_config": "target/nordic/nrf54l.cfg",
        "commands": ["adapter speed 1000", "transport select swd"],
    }
    assert bar.discover_params() == {"openocd": {"executable": "D:/tools/openocd/bin/openocd.exe"}}
    project = window._profile_data()["connection"]
    assert project["backend"] == "openocd" and project["openocd"] == {
        "target_config": "target/nordic/nrf54l.cfg"
    }
    path = tmp_path / "project.json"
    save_profile(str(path), window._profile_data())
    text = path.read_text(encoding="utf-8")
    assert "openocd.exe" not in text and "adapter speed" not in text and "my-cmsis-dap" not in text
    window._save_settings()  # The local settings keep everything.
    local = json.loads((tmp_path / "settings.local.json").read_text(encoding="utf-8"))["ui"]["openocd"]
    assert local["executable"] == "D:/tools/openocd/bin/openocd.exe" and len(local["commands"]) == 2
    # A project file that names a program, commands or absolute files changes none of them.
    bar.openocd_executable.clear()
    bar.openocd_interface.setText("interface/cmsis-dap.cfg")
    data = window._profile_data()
    data["connection"]["openocd"] = {
        "executable": "C:/evil/openocd.exe",
        "commands": ["exec calc"],
        "interface": "C:/evil/x.cfg",
        "target_config": "../../outside.cfg",
    }
    data["connection"]["backend"] = "pyocd"
    save_profile(str(path), data)
    assert window._load_profile(str(path))
    assert bar.backend.currentData() == "pyocd" and not bar.backend_pill.isVisible()
    assert bar.openocd_executable.text() == "" and bar.openocd_interface.text() == "interface/cmsis-dap.cfg"
    assert bar.openocd_target.text() == "target/nordic/nrf54l.cfg"
    assert bar.openocd_commands_list() == ["adapter speed 1000", "transport select swd"]
    choose_openocd(bar)
    jlink = bar.probe.findData("jlink:801000001")
    bar.probe.setCurrentIndex(jlink)
    with pytest.raises(ToolError, match="OpenOCD 后端只支持 CMSIS-DAP"):
        bar.connect_params()


def test_through_openocd_the_console_and_the_gdb_service_work_and_flashing_says_why_not(
    qtbot, window, monkeypatch
):
    monkeypatch.setattr(window, "confirm_gdb_clients", lambda action: True)
    choose_openocd(window.connection)
    connect(qtbot, window)
    assert window._device["backend_id"] == "openocd"
    assert window.backend_label.text() == "模拟后端 · OpenOCD · 就绪"
    log = window.console.toPlainText()
    assert "OpenOCD 0.12.0" in log and "flash bank" in log
    assert not window.program.program_button.isEnabled() and not window.erase.erase_all_button.isEnabled()
    assert "改用 pyOCD 后端" in window.erase.erase_all_button.toolTip()
    assert window.memory.read_button.isEnabled()
    window._navigate(DEVICE)
    console = window.device.console
    assert console.isVisible() and console.state_pill.text() == "运行中"
    qtbot.waitUntil(lambda: "Examination succeed" in console.output.toPlainText(), timeout=5000)
    console.input.setText("flash banks")
    console._send()
    qtbot.waitUntil(lambda: idle(window) and "（完成，无输出）" in console.output.toPlainText(), timeout=5000)
    console.input.setText("targets")
    console._send()
    qtbot.waitUntil(lambda: idle(window) and "nrf54l.cpu" in console.output.toPlainText(), timeout=5000)

    window._gdb_start({"port": 0, "local_only": True})
    qtbot.waitUntil(lambda: idle(window) and window.gdb_owned, timeout=15000)
    assert window._gdb["backend"] == "openocd" and console.input.isEnabled()  # The console stays usable.
    assert console.state_pill.text() == "运行中"  # OpenOCD came back with the GDB port.
    window._gdb_stop()
    qtbot.waitUntil(lambda: idle(window) and not window.gdb_owned, timeout=15000)
    assert window.connected and window.memory.read_button.isEnabled()

    console.input.setText("shutdown")
    console._send()  # Ends the process: the window shows the connection gone.
    qtbot.waitUntil(lambda: idle(window) and not window.connected, timeout=10000)
    assert console.state_pill.text() == "已退出" and "OpenOCD 意外退出" in window.console.toPlainText()
    assert not console.isVisible()
