"""Capture the desktop UI in every main state, using only the demo backend.

Run from the repository root:

    .venv/Scripts/python scripts/preview_ui.py --output captures/ui-review

By default the window is rendered off screen with the system fonts, so nothing appears on the
desktop; ``--native`` renders through the real window system instead.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from pathlib import Path


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", default="captures/ui-review")
    parser.add_argument("--width", type=int, default=1180)
    parser.add_argument("--height", type=int, default=780)
    parser.add_argument("--theme", choices=["light", "dark", "both"], default="both")
    parser.add_argument(
        "--only",
        choices=["all", "rtt", "probes", "storage", "watch", "fault", "serial", "flow", "debug"],
        default="all",
        help="capture only the RTT page, the probe list in the simulated probe scenarios, "
        "backups, comparisons and several images, the variable page, the diagnostics page, "
        "the serial terminal, automatic verification, or the GDB service and OpenOCD",
    )
    parser.add_argument("--native", action="store_true", help="render through the window system")
    args = parser.parse_args()
    if not args.native:
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        if sys.platform == "win32":
            os.environ.setdefault(
                "QT_QPA_FONTDIR", os.path.join(os.environ.get("WINDIR", r"C:\Windows"), "Fonts")
            )

    from intelhex import IntelHex
    from PySide6.QtCore import QEventLoop, QStandardPaths, Qt
    from PySide6.QtGui import QPainter
    from PySide6.QtWidgets import QApplication

    from daplink_tools.core.svd import builtin_zip
    from daplink_tools.ui.main_window import PAGES, MainWindow
    from daplink_tools.ui.pages import PlanDialog
    from daplink_tools.ui.watch_page import PLOT

    output = Path(args.output).resolve()
    output.mkdir(parents=True, exist_ok=True)
    app = QApplication([])
    app.setOrganizationName("DAPLinkTools")
    app.setApplicationName("DAPLinkTools-Preview")
    QStandardPaths.setTestModeEnabled(True)
    app.setStyle("Fusion")
    errors: list[str] = []

    def pump(seconds: float = 0.15) -> None:
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            app.processEvents(QEventLoop.ProcessEventsFlag.AllEvents, 20)

    def wait(condition, timeout: float = 15.0) -> None:
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            app.processEvents(QEventLoop.ProcessEventsFlag.AllEvents, 20)
            if condition():
                pump(0.1)
                return
        raise TimeoutError("UI preview timed out")

    # A realistic image: bootloader, application and a settings page in three segments.
    firmware = output / "merged-demo.hex"
    image = IntelHex()
    for start, size in ((0x0, 0xA000), (0xC000, 0x4E000), (0x170000, 0x2000)):
        for offset in range(0, size, 4):
            image.puts(start + offset, (start + offset).to_bytes(4, "little"))
    image.write_hex_file(str(firmware))
    # Beside it, the partition table of an nRF Connect SDK build, so the map shows partitions.
    partitions = {
        "mcuboot": (0x0, 0xC000),
        "mcuboot_pad": (0xC000, 0x800),
        "app": (0xC800, 0x77800),
        "mcuboot_secondary": (0x84000, 0x78000),
        "littlefs_storage": (0xFC000, 0x74000),
        "settings_storage": (0x170000, 0xD000),
    }
    (output / "partitions.yml").write_text(
        "".join(
            f"{name}:\n  address: 0x{start:x}\n  end_address: 0x{start + size:x}\n"
            f"  region: flash_primary\n  size: 0x{size:x}\n"
            for name, (start, size) in partitions.items()
        ),
        encoding="utf-8",
    )
    others = [output / "bootloader.hex", output / "app_update.bin"]
    for path in others:
        path.write_bytes(bytes(range(256)) * 16)

    for mode in ["light", "dark"] if args.theme == "both" else [args.theme]:
        settings = output / f"settings-{mode}.json"
        settings.unlink(missing_ok=True)
        window = MainWindow(demo=True, settings_path=str(settings))
        window._set_theme(mode)
        window.rtt.record_dir.setText(str(output / "rtt-logs"))  # Capture logs stay with the previews.
        window.variables.set_record_dir(str(output / "watch"))  # So do variable records.
        window.resize(args.width, args.height)
        window.show()

        def save(name: str, widget=None) -> None:
            pump()
            if not (widget or window).grab().save(str(output / f"{mode}-{name}.png")):
                errors.append(f"could not save {name}")

        def idle() -> bool:
            return window.client.ready and not window.client.busy and window._flow is None

        def rtt_states() -> None:
            rtt = window.rtt

            def rtt_running(after: int = 0) -> bool:
                snapshot = rtt.snapshot
                return idle() and snapshot.get("state") == "running" and snapshot.get("generation", 0) > after

            def send(text: str, hex_mode: bool = False) -> None:
                rtt.send_mode.setCurrentIndex(1 if hex_mode else 0)
                rtt.input.setText(text)
                rtt._send()
                pump(0.4)

            window._navigate(PAGES.index("rtt"))
            save("14-rtt-idle")
            window._rtt_start()
            wait(rtt_running)
            pump(2.2)  # A few heartbeats from the demo firmware.
            send("help")
            send("版本 1.2.0，你好 RTT")
            send("01 02 A0 FF", hex_mode=True)
            send("status")
            pump(1.2)
            save("15-rtt-running")

            rtt.tabs.select(0)
            rtt.filter.setText("echo")
            rtt._apply_filter()
            save("16-rtt-filter")
            rtt.filter.clear()
            rtt._apply_filter()
            rtt.tabs.select(None)
            rtt.hex_button.setChecked(True)
            pump(0.2)  # Let the filter's clear button finish fading out.
            save("17-rtt-hex")
            rtt.hex_button.setChecked(False)

            # Flash from the terminal: the window stays here and the new firmware's boot shows up.
            generation = rtt.snapshot.get("generation", 0)
            window._choose_firmware(str(firmware))
            wait(lambda: window._image is not None)
            window._flash_shortcut()
            wait(lambda: rtt_running(generation))
            pump(1.2)
            save("18-rtt-after-flash")

            # A failed operation leaves capture paused until the operator resumes it.
            bad = output / "bad-address.bin"
            bad.write_bytes(b"\x01\x02\x03\x04")
            window._choose_firmware(str(bad))
            window.program.base.setText("0x40000000")
            wait(lambda: window._image is not None)
            window._flash_shortcut()
            wait(lambda: idle() and rtt.snapshot.get("reason") == "operation_failed")
            save("19-rtt-paused")
            window._rtt_command("rtt_resume")
            wait(rtt_running)

            window.resize(window.minimumSize())  # The settings panel folds away on its own.
            save("20-rtt-minimum-size")
            window.resize(args.width, args.height)

            # The terminal in a window of its own; the main window keeps a placeholder.
            window._detach_rtt()
            pump(0.6)
            save("21-rtt-window", window.rtt_window)
            save("22-rtt-placeholder")
            window._dock_rtt(True)
            rtt.set_font_size(11)  # Smaller text, more lines.
            pump(0.3)
            save("23-rtt-small-text")
            rtt.set_font_size(13)

            # Log files: the menu, the complete log exported while capturing, then after stopping.
            menu = rtt.more_button.menu()
            menu.popup(rtt.more_button.mapToGlobal(rtt.more_button.rect().bottomLeft()))
            pump(0.3)
            save("24-rtt-menu", menu)
            menu.hide()
            rtt.export_full_to(str(output / f"{mode}-rtt-full.log"))
            wait(lambda: rtt.banner.title.text() in ("已导出完整日志", "导出完整日志失败"))
            save("25-rtt-export")
            window._rtt_command("rtt_stop")
            wait(lambda: idle() and not rtt.snapshot.get("enabled"))
            rtt.settings_area.ensureWidgetVisible(rtt.record_status)
            save("26-rtt-logs-stopped")

        def probe_states() -> None:
            """The probe list and connection failures, each simulated scenario in a window of its own."""

            def scenario(name: str, connection: dict | None = None) -> MainWindow:
                path = output / f"settings-{mode}-{name}.json"
                path.unlink(missing_ok=True)
                if connection:
                    path.write_text(json.dumps({"version": 1, "connection": connection}), encoding="utf-8")
                other = MainWindow(demo=True, settings_path=str(path), demo_scenario=name)
                other._set_theme(mode)
                other.resize(args.width, args.height)
                other.show()
                wait(lambda: other._discovery_seen is not None and settled(other))
                return other

            def settled(other) -> bool:
                return other.client.ready and not other.client.busy and other._flow is None

            def shoot(other, name: str, popup: bool = False) -> None:
                """The window; with ``popup`` the open probe list drawn where it opens."""
                pump()
                shot = other.grab()
                if popup:
                    box = other.connection.probe
                    box.showPopup()
                    pump(0.3)
                    container = box.view().window()
                    painter = QPainter(shot)
                    painter.drawPixmap(other.mapFromGlobal(container.geometry().topLeft()), container.grab())
                    painter.end()
                    box.hidePopup()
                if not shot.save(str(output / f"{mode}-{name}.png")):
                    errors.append(f"could not save {name}")

            def connect_jlink(other) -> None:
                box = other.connection.probe
                box.setCurrentIndex(box.findData("jlink:801000001"))
                other._navigate(PAGES.index("device"))
                other._connect_clicked()
                wait(lambda: settled(other) and (other.connected or not other.device.banner.isHidden()))

            def close(other) -> None:
                wait(lambda: settled(other))
                other.close()
                pump(0.3)

            mixed = scenario("mixed")
            shoot(mixed, "30-probes-list", popup=True)
            connect_jlink(mixed)
            shoot(mixed, "31-device-jlink")
            close(mixed)
            missing = scenario("missing_sdk", {"probe_type": "jlink", "probe_id": "801000001"})
            shoot(missing, "32-probes-missing-sdk", popup=True)
            close(missing)
            duplicate = scenario(
                "duplicate_serial", {"probe_type": "cmsisdap", "probe_id": "DEMO-CMSIS-DAP-001"}
            )
            shoot(duplicate, "33-probes-duplicate", popup=True)
            close(duplicate)
            busy = scenario("jlink_busy")
            connect_jlink(busy)
            shoot(busy, "34-probe-busy")
            close(busy)
            window._set_theme(mode)

        def settled() -> bool:
            return idle() and not window.storage.busy and not window.comparer.busy

        def storage_states() -> None:
            """Backups, comparisons and several images, with files kept beside the previews."""
            folder = output / "backups"
            for item in folder.glob("*") if folder.is_dir() else ():
                item.unlink()
            backup, compare, program = window.backup, window.compare, window.program
            backup.set_folder(str(folder))
            if not window.connected:
                window._connect_clicked()
                wait(lambda: idle() and window.connected)

            def back_up(note: str, regions: set[str], ranges=(), data_format: str = "ihex") -> None:
                window._navigate(PAGES.index("backup"))
                wait(settled)
                for box, region in backup._region_checks:
                    box.setChecked(region["name"] in regions)
                backup.custom.clear()
                for address, length in ranges:
                    backup.custom.add_row(address, length)
                backup.note.setText(note)
                backup.format.setCurrentIndex(("ihex", "bin").index(data_format))

            def write(address: str, data: str) -> None:
                window.confirm_plan = lambda plan: True
                window.memory.write_address.setText(address)
                window.memory.source.setCurrentIndex(0)
                window.memory.data.setPlainText(data)
                window._write()
                wait(idle)
                window.memory.clear_banner()

            back_up("升级前整片备份", {"RRAM", "UICR"}, data_format="bin")
            save("40-backup-new")
            window._backup()
            wait(lambda: settled() and backup.loaded() is not None)
            back_up("出厂校准数据", set(), [("0x0017C000", "0x1000")])
            window._backup()
            wait(lambda: settled() and len(backup.model.entries) == 2 and backup.loaded() is not None)
            backup.scroll.ensureWidgetVisible(backup.restore_button)
            save("41-backup-list")

            # The settings record changes on the chip; the backup shows where.
            write("0x0017C010", "63 68 61 6E 6E 65 6C 3D 32 35")
            window._compare_backup()
            wait(lambda: settled() and compare.result() is not None)
            save("42-compare-diff")
            compare.scroll.ensureWidgetVisible(compare.hex)
            save("43-compare-diff-detail")
            compare.scroll.verticalScrollBar().setValue(0)

            def capture_restore(plan: dict) -> bool:
                dialog = PlanDialog(plan, window._device, True, window)
                dialog.show()
                save("44-confirm-restore", dialog)
                dialog.close()
                return True

            window._navigate(PAGES.index("backup"))
            wait(lambda: settled() and backup.loaded() is not None)
            window.confirm_plan = capture_restore
            window._restore_backup()
            wait(lambda: settled() and not backup.banner.isHidden())
            save("45-backup-restored")

            # Bootloader, application and settings, programmed together.
            images = output / "images"
            images.mkdir(exist_ok=True)
            boot, app_bin, data = (
                images / "bootloader.hex",
                images / "application.bin",
                images / "settings.hex",
            )
            for target, start, size in ((boot, 0x0, 0x8000), (data, 0x170000, 0x1000)):
                part = IntelHex()
                part.puts(start, bytes(range(256)) * (size // 256))
                part.write_hex_file(str(target))
            app_bin.write_bytes(bytes(range(255, -1, -1)) * 0x300)
            window._navigate(0)
            window._choose_images([str(boot), str(app_bin), str(data)])
            program._image_rows[1]["base"].setText("0x00006000")  # Into the bootloader.
            wait(lambda: window._image is not None)
            save("46-program-overlap")
            program._image_rows[1]["base"].setText("0x0000C000")
            wait(lambda: window._image is not None and not window._image["overlaps"])
            save("47-program-images")
            window._flash()
            wait(lambda: idle() and not program.result.isHidden())
            save("48-program-images-done")

            # A byte changed after programming: verifying points at it, and the comparison shows it.
            write("0x0000C010", "EE")
            window._navigate(0)
            program.clear_banner()
            window._verify()
            wait(lambda: idle() and not program.result.isHidden())
            save("49-verify-mismatch")
            before = compare.result()
            program.result.action_button.click()
            wait(lambda: settled() and compare.result() is not before)
            save("50-compare-verify")

        def watch_states() -> None:
            """The variable page on the sample firmware's variables, which the demo backend runs."""
            page = window.variables
            elf = Path(__file__).resolve().parents[1] / "examples" / "sample-firmware" / "sample.elf"
            window._navigate(PAGES.index("watch"))
            save("60-watch-empty")
            page.set_elf(str(elf))
            wait(lambda: page.elf is not None and page._elf_note == "")
            for expression in (
                "g_tick",
                "g_temperature",
                "g_samples",
                "g_state.mode",
                "g_state.sensors[0].raw",
                "g_state.sensors[0].celsius",
                "g_state.average",
                "app_step::calls",
            ):
                page.add_expression(expression)
            model = page.model
            for row in model.rows:
                if row.name in ("g_temperature", "g_state.sensors[0].celsius"):
                    index = model.index(model.position(row.uid), PLOT)
                    model.setData(index, 2, Qt.ItemDataRole.CheckStateRole)
            page.table.scrollToTop()
            save("61-watch-items")
            page.window_combo.setCurrentIndex(page.window_combo.findData(10.0))
            page.record_button.setChecked(True)
            window._watch_start()
            wait(lambda: idle() and page.snapshot.get("state") == "running")
            pump(6.0)  # Six seconds of curves.
            page.table.scrollToTop()
            save("62-watch-sampling")
            page.show_wave(next(row.uid for row in model.rows if row.name == "g_samples"))
            pump(0.6)
            save("63-watch-wave")
            page.mode.setCurrentIndex(0)

            # F5 on the variable page flashes and stays; the unchanged ELF lets sampling go on.
            window._choose_firmware(str(firmware))
            wait(lambda: window._image is not None and window.program.program_button.isEnabled())
            window._navigate(PAGES.index("watch"))
            window._flash_shortcut()
            wait(lambda: idle() and page.banner.action_button.text() == "继续采样", timeout=60.0)
            save("64-watch-flashed")
            page.banner.action_button.click()
            wait(lambda: idle() and page.snapshot.get("state") == "running")
            window.resize(window.minimumSize())
            pump(1.0)
            save("65-watch-minimum-size")
            window.resize(args.width, args.height)
            window._watch_command("watch_stop")
            wait(lambda: idle() and page.snapshot.get("state") == "stopped")
            pump(0.4)

        def fault_states() -> None:
            """The diagnostics page on the demo target stopped in a UsageFault, in a window of its own."""
            examples = Path(__file__).resolve().parents[1] / "examples"
            path = output / f"settings-{mode}-fault.json"
            path.unlink(missing_ok=True)
            other = MainWindow(demo=True, settings_path=str(path), demo_scenario="fault")
            other._set_theme(mode)
            other.resize(args.width, args.height)
            other.show()

            def settled() -> bool:
                return other.client.ready and not other.client.busy and other._flow is None

            def shoot(name: str) -> None:
                pump()
                if not other.grab().save(str(output / f"{mode}-{name}.png")):
                    errors.append(f"could not save {name}")

            try:
                wait(lambda: settled() and other.connection.probe_count() == 2)
                page = other.diagnostics
                page.set_snapshot_dir(str(output / "snapshots"))
                other._navigate(PAGES.index("diagnostics"))
                shoot("70-diagnostics-empty")
                page.set_elf(str(examples / "sample-firmware" / "sample.elf"))
                wait(lambda: page.elf is not None and page._elf_note == "")
                other._take_snapshot()
                wait(lambda: settled() and page.report is not None)
                page.report_area.verticalScrollBar().setValue(0)
                shoot("71-fault-report")
                page.basis_button.setChecked(True)
                pump(0.2)
                page.report_area.verticalScrollBar().setValue(page.trace_card.y() - 12)
                shoot("72-fault-backtrace")
                page.show_part("peripherals")
                page.load_svd({"source": "file", "path": str(examples / "sample-device.svd")})
                wait(lambda: page.svd is not None and page._expanded is not None)
                page.select_peripheral("TIMER1")
                wait(lambda: page.peripheral() == "TIMER1" and page._expanded is not None)
                page.read_button.click()
                wait(lambda: settled() and "TIMER1" in page._read_at)
                page.fields_button.setChecked(True)
                shoot("73-peripherals")
                if builtin_zip() is not None:
                    page.fields_button.setChecked(False)
                    page.load_svd({"source": "pyocd", "name": "nrf54l15.svd"})
                    wait(lambda: page.svd is not None and page._expanded is not None, timeout=30.0)
                    page.peripheral_search.setText("timer")
                    page.select_peripheral("GLOBAL_TIMER00_S")
                    wait(lambda: page.peripheral() == "GLOBAL_TIMER00_S" and page._expanded is not None)
                    shoot("74-peripherals-target-svd")
                page.show_part("fault")
                page.report_area.verticalScrollBar().setValue(0)
                other.resize(other.minimumSize())
                pump(0.6)
                shoot("75-diagnostics-minimum-size")
            finally:
                wait(lambda: not other.client.busy)
                other.close()
                pump(0.3)

        def serial_states() -> None:
            """The terminal page on the simulated probe's UART: idle, then open with traffic."""
            from daplink_tools.backends.demo_uart import PORT

            window._navigate(PAGES.index("rtt"))
            window._set_terminal_mode("serial")
            serial = window.serial
            serial.record_dir.setText(str(output / "serial-logs"))
            wait(lambda: serial.port_combo.findData(PORT) >= 0)
            index = serial.port_combo.findData(PORT)
            serial.port_combo.setCurrentIndex(index)
            serial._port_chosen(index)
            save("80-serial-idle")
            serial.open_button.click()
            wait(lambda: serial.snapshot.get("state") == "open")
            if not window.connected:
                window._connect_clicked()
                wait(lambda: idle() and window.connected)
            window._control("reset")
            wait(lambda: "[UART] Demo boot" in serial.visible_text())
            wait(idle)
            for text in ("help", "ping"):
                serial.input.setText(text)
                serial._send()
            wait(lambda: "pong" in serial.visible_text())
            save("81-serial-open")
            serial.open_button.click()
            wait(lambda: serial.snapshot.get("state") == "closed")
            window._set_terminal_mode("rtt")

        def flow_states() -> None:
            """Automatic verification on the program page: editing, a passed run and a failed one."""
            from daplink_tools.ui.flow_panel import new_flow

            sample = Path(__file__).resolve().parents[1] / "examples" / "sample-firmware" / "sample.elf"
            window._navigate(0)
            window._choose_firmware(str(sample))
            wait(lambda: window._image is not None)
            window.program.set_mode(1)
            flows = window.program.flows
            flows.report_dir = str(output / "reports")
            flows._show_report_dir()
            flow = new_flow("启动自检")
            flow["sources"] = {
                "rtt": {"kind": "rtt", "elf": str(sample)},
                "uart": {"kind": "serial", "port": "probe", "baudrate": 115200},
            }
            flow["steps"] = [
                {"type": "program", "use_program_images": True, "run_after": True},
                {"type": "wait", "source": "rtt", "match": {"contains": "RTT ready"}, "timeout_ms": 10000},
                {"type": "wait", "source": "uart", "match": {"regex": r"^\[UART\] Demo boot (\d+)$"}},
                {"type": "send", "source": "uart", "text": "selftest\r\n"},
                {
                    "type": "wait",
                    "source": "uart",
                    "match": {"regex": r"^selftest: (\d+) passed, 0 failed$"},
                    "fail": [{"regex": r"[1-9]\d* failed"}],
                    "timeout_ms": 3000,
                },
                {"type": "observe", "source": "rtt", "duration_ms": 1500, "fail": [{"contains": "[ERR]"}]},
            ]
            flows.add_draft(flow)
            rows = [flows.items.item(row).data(256) for row in range(flows.items.count())]
            flows.items.setCurrentRow(rows.index(("step", 4)))
            save("85-flow-editor")
            flows._run()
            wait(idle, timeout=40.0)
            flows.items.setCurrentRow(rows.index(("step", 4)))
            save("86-flow-passed")
            draft = flows.draft()
            draft["steps"][3]["text"] = "selftest fail\r\n"
            flows._fill_items(("settings",))
            flows._run()
            wait(idle, timeout=40.0)
            flows.items.setCurrentRow(rows.index(("step", 4)))
            save("87-flow-failed")
            window.program.set_mode(0)

        def debug_states() -> None:
            """The GDB service on the device page, then the OpenOCD backend with its console."""
            import socket

            window.confirm_gdb_takeover = lambda busy: True  # Preview: no question dialogs.
            window.confirm_gdb_clients = lambda action: True
            if not window.connected:
                window._connect_clicked()
                wait(lambda: idle() and window.connected)
            window._navigate(PAGES.index("device"))
            card = window.device.debug
            card.port.setText("0")  # A free port: 3333 may be taken on this computer.
            window._gdb_start(card.params())
            wait(lambda: idle() and window.gdb_owned)
            window.device.scroll.ensureWidgetVisible(window.device.debug, 0, 0)
            save("90-gdb-listening")
            client = socket.create_connection(("127.0.0.1", window._gdb["port"]), timeout=5)
            try:
                wait(lambda: window._gdb.get("state") == "attached")
                save("91-gdb-attached")
            finally:
                client.close()
            wait(lambda: window._gdb.get("state") == "listening")
            window._gdb_stop()
            wait(lambda: idle() and not window.gdb_owned)
            window._disconnect()
            wait(lambda: idle() and not window.connected)
            bar = window.connection
            bar.backend.setCurrentIndex(bar.backend.findData("openocd"))
            bar.popover.show_below(bar.settings_button)
            save("92-connection-openocd", bar.popover)
            bar.popover.hide()
            window._connect_clicked()
            wait(lambda: idle() and window.connected)
            console = window.device.console
            for command in ("flash banks", "targets"):
                console.input.setText(command)
                console._send()
                wait(idle)
            window.device.scroll.ensureWidgetVisible(console, 0, 0)
            save("93-device-openocd")
            window._disconnect()
            wait(lambda: idle() and not window.connected)
            bar.backend.setCurrentIndex(bar.backend.findData("pyocd"))
            card.port.setText("3333")

        try:
            wait(lambda: idle() and window.connection.probe_count() == 2)
            if args.only in ("serial", "flow", "debug"):
                {"serial": serial_states, "flow": flow_states, "debug": debug_states}[args.only]()
                continue
            if args.only == "rtt":
                rtt_states()
                continue
            if args.only == "probes":
                probe_states()
                continue
            if args.only == "storage":
                storage_states()
                continue
            if args.only == "watch":
                watch_states()
                continue
            if args.only == "fault":
                fault_states()
                continue
            window._recent = [str(path) for path in others]
            window.program.set_recent(window._recent)
            save("01-program-empty")

            window._choose_firmware(str(firmware))
            wait(lambda: window._image is not None)
            save("02-program-file")

            # Capture a real flash mid-way. The window's own progress slot runs first, so the
            # frame is current; grab without pumping events, which would re-enter the client.
            captured: list[str] = []

            def capture_progress(phase: str, value: int) -> None:
                if phase == "擦写" and value >= 30 and not captured:
                    captured.append(phase)
                    if not window.grab().save(str(output / f"{mode}-03-program-progress.png")):
                        errors.append("could not save 03-program-progress")

            window.client.progress.connect(capture_progress)
            window._flash()
            wait(lambda: idle() and window.connected)
            window.client.progress.disconnect(capture_progress)
            if not captured:
                errors.append(f"{mode}: no progress frame captured")
            save("04-program-done")

            window._navigate(1)
            window.memory.length.setText("0x200")
            window._read()
            wait(lambda: idle() and bool(window.memory.model.raw))
            save("05-memory-read")
            window.memory.mode.setCurrentIndex(1)
            window.memory.write_address.setText("0x20000000")
            window.memory.data.setPlainText("01 02 A0 FF 55 AA")
            save("06-memory-write")
            window.memory.mode.setCurrentIndex(0)

            window._navigate(2)
            window.erase.address.setText("0x0C100")
            window.erase.length.setText("0x2000")
            save("07-erase")

            def capture_dialog(plan: dict) -> bool:
                dialog = PlanDialog(plan, window._device, True, window)
                dialog.show()
                save("08-confirm-erase", dialog)
                dialog.close()
                return False

            window.confirm_plan = capture_dialog
            window._erase_range()
            wait(lambda: idle() and window.erase.banner.isHidden())

            window._navigate(PAGES.index("device"))
            save("09-device")

            window._navigate(0)
            window.connection.popover.show_below(window.connection.settings_button)
            save("10-connection-settings", window.connection.popover)
            window.connection.popover.hide()

            window._set_console(True)
            save("11-console")
            window._set_console(False)

            window.program.base.setText("0x40000000")
            bad = output / "bad-address.bin"
            bad.write_bytes(b"\x01\x02\x03\x04")
            window._choose_firmware(str(bad))
            window.program.base.setText("0x40000000")
            wait(lambda: window._image is not None)
            window._flash()
            wait(idle)
            save("12-program-error")

            window.resize(window.minimumSize())
            window._choose_firmware(str(firmware))
            wait(lambda: window._image is not None)
            save("13-minimum-size")
            window.resize(args.width, args.height)
            rtt_states()
            probe_states()
            storage_states()
            watch_states()
            fault_states()
            serial_states()
            flow_states()
            debug_states()
        except TimeoutError as exc:
            errors.append(f"{mode}: {exc}")
        finally:
            wait(lambda: not window.client.busy)
            window.close()
            pump(0.3)

    if errors:
        print("\n".join(errors))
        return 1
    print(f"UI previews saved to {output}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
