"""Capture the desktop UI in every main state, using only the demo backend.

Run from the repository root:

    .venv/Scripts/python scripts/preview_ui.py --output captures/ui-review

By default the window is rendered off screen with the system fonts, so nothing appears on the
desktop; ``--native`` renders through the real window system instead.
"""

from __future__ import annotations

import argparse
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
    parser.add_argument("--native", action="store_true", help="render through the window system")
    args = parser.parse_args()
    if not args.native:
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        if sys.platform == "win32":
            os.environ.setdefault(
                "QT_QPA_FONTDIR", os.path.join(os.environ.get("WINDIR", r"C:\Windows"), "Fonts")
            )

    from intelhex import IntelHex
    from PySide6.QtCore import QEventLoop, QStandardPaths
    from PySide6.QtWidgets import QApplication

    from daplink_tools.ui.main_window import MainWindow
    from daplink_tools.ui.pages import PlanDialog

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
    others = [output / "bootloader.hex", output / "app_update.bin"]
    for path in others:
        path.write_bytes(bytes(range(256)) * 16)

    for mode in ["light", "dark"] if args.theme == "both" else [args.theme]:
        settings = output / f"settings-{mode}.json"
        settings.unlink(missing_ok=True)
        window = MainWindow(demo=True, settings_path=str(settings))
        window._set_theme(mode)
        window.resize(args.width, args.height)
        window.show()

        def save(name: str, widget=None) -> None:
            pump()
            if not (widget or window).grab().save(str(output / f"{mode}-{name}.png")):
                errors.append(f"could not save {name}")

        def idle() -> bool:
            return window.client.ready and not window.client.busy and window._flow is None

        try:
            wait(lambda: idle() and window.connection.probe_count() == 1)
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

            window._navigate(3)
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
