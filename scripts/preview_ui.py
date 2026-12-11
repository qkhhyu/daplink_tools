"""Capture the actual desktop UI with native fonts, using only the demo backend.

Run from the repository root: .venv/Scripts/python scripts/preview_ui.py
"""

from __future__ import annotations

import argparse
from pathlib import Path

from PySide6.QtCore import QStandardPaths, QTimer
from PySide6.QtWidgets import QApplication

from daplink_tools.ui.main_window import MainWindow
from daplink_tools.ui.theme import STYLE


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", default="captures/ui-review")
    parser.add_argument("--width", type=int, default=1240)
    parser.add_argument("--height", type=int, default=860)
    args = parser.parse_args()
    output = Path(args.output).resolve()
    output.mkdir(parents=True, exist_ok=True)
    app = QApplication([])
    app.setOrganizationName("DAPLinkTools")
    app.setApplicationName("DAPLinkTools-Preview")
    QStandardPaths.setTestModeEnabled(True)
    app.setStyle("Fusion")
    app.setStyleSheet(STYLE)
    window = MainWindow(demo=True)
    window._settings_path = str(output / "settings.local.json")
    window.resize(args.width, args.height)
    window.ensurePolished()
    errors = []
    window._show_error = lambda message, **kwargs: errors.append(message)

    def ready():
        return window.client.ready and not window.client.busy

    def wait_for(condition, callback):
        if condition():
            QTimer.singleShot(80, callback)
        else:
            QTimer.singleShot(50, lambda: wait_for(condition, callback))

    def save(name):
        if not window.grab().save(str(output / name)):
            errors.append(f"Could not save {name}")

    def start():
        save("empty.png")
        window.request("connect", window.connection.config().to_dict())
        wait_for(lambda: ready() and window.connected, inspect)

    def inspect():
        firmware = output / "application-demo.bin"
        firmware.write_bytes(bytes(range(256)) * 64)
        window.program.set_path(str(firmware))
        window.request("inspect", {"source": "program"})
        wait_for(lambda: ready() and window.program.preview_stack.currentIndex() == 1, program)

    def program():
        save("program.png")
        window.request("prepare", {"source": "program"})
        wait_for(lambda: ready() and "逐字节读回校验通过" in window.log_view.toPlainText(), memory)

    def memory():
        window.navigation.setCurrentRow(1)
        window.request("read", {})
        wait_for(lambda: ready() and bool(window.memory.model.raw), erase)

    def erase():
        save("memory.png")
        window.navigation.setCurrentRow(2)
        QTimer.singleShot(80, finish)

    def finish():
        save("erase.png")
        window.close()
        app.quit()

    def timeout():
        errors.append("UI preview timed out")
        if window.client.busy:
            window.client.cancel()
        app.quit()

    wait_for(lambda: ready() and window.connection.probe.count() == 1, start)
    QTimer.singleShot(20_000, timeout)
    app.exec()
    if errors:
        print("\n".join(errors))
        return 1
    print(f"UI previews saved to {output}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
