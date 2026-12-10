from __future__ import annotations

import argparse
import sys

from PySide6.QtWidgets import QApplication

from .ui.main_window import MainWindow
from .ui.theme import STYLE


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="DAPLink 桌面烧录与内存工具")
    parser.add_argument("--demo", action="store_true", help="使用内存模拟探针，不访问硬件")
    parser.add_argument("--profile", help="加载 JSON 项目配置，不自动连接或执行操作")
    args = parser.parse_args(argv)
    app = QApplication(sys.argv[:1])
    app.setOrganizationName("DAPLinkTools")
    app.setApplicationName("DAPLinkTools-Demo" if args.demo else "DAPLinkTools")
    app.setStyle("Fusion")
    app.setStyleSheet(STYLE)
    window = MainWindow(demo=args.demo, profile=args.profile)
    window.show()
    return app.exec()
